"""
clipper.py — делает из одного длинного видео несколько коротких вариантов
с разными хуками, субтитрами, без пауз и с выровненным звуком.

Запуск без бота (для проверки):
    python clipper.py "C:\\путь\\к\\видео.mp4" "ниша: микрозелень, CTA: напиши ЗЕЛЕНЬ"
Готовые ролики появятся в папке output\\.
"""
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import requests

GROQ = "https://api.groq.com/openai/v1"
BASE = Path(__file__).resolve().parent

# Настройки нарезки пауз
MAX_GAP = 0.32   # пауза длиннее этого (сек) вырезается
PAD_IN = 0.06    # запас перед словом
PAD_OUT = 0.12   # запас после слова
FILLER = re.compile(r"^(э+(-э+)*м*|м+(-м+)*|эм+|ам+|хм+|а+(-а+)+|аа+|ну-у+)$", re.I)  # «э-э», «м-м» вырезаем
W, H = 1080, 1920


# ---------------------------------------------------------------- настройки
def load_settings(path=None):
    """Читает settings.env (KEY=VALUE) в переменные окружения."""
    path = Path(path or BASE / "settings.env")
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def env(name, default=""):
    return os.environ.get(name, default).strip()


class Cfg:
    def __init__(self):
        self.groq_key = env("GROQ_API_KEY")
        self.language = env("LANGUAGE", "ru")
        self.variants = max(1, min(8, int(env("VARIANTS", "4") or 4)))
        self.llm_model = env("LLM_MODEL", "openai/gpt-oss-120b")
        self.llm_fallback = env("LLM_FALLBACK_MODEL", "openai/gpt-oss-20b")
        self.whisper_model = env("WHISPER_MODEL", "whisper-large-v3")
        self.whisper_prompt = env("WHISPER_PROMPT")
        self.font = env("FONT")  # пусто = шрифт из стиля
        self.preset = env("CAPTION_STYLE", "hormozi").lower()
        self.position = env("SUB_POSITION", "bottom").lower()
        self.zoom_cuts = env("ZOOM_CUTS", "1") == "1"
        self.progress_bar = env("PROGRESS_BAR", "0") == "1"
        self.music = env("MUSIC", "1") == "1"
        self.music_volume = float(env("MUSIC_VOLUME", "0.12") or 0.12)
        self.censor = env("CENSOR", "beep").lower()      # beep / mute / off
        self.callouts = env("CALLOUTS", "1") == "1"
        self.cta_card = env("CTA_CARD", "1") == "1"
        self.cleanup = env("TRANSCRIPT_CLEANUP", "1") == "1"
        self.kazakh_fix = env("KAZAKH_FIX", "1") == "1"
        self.speed = max(1.0, min(1.3, float(env("SPEED", "1.1") or 1.1)))
        self.hook_style = env("HOOK_STYLE", "box").lower()        # box / captions / none
        self.callout_style = env("CALLOUT_STYLE", "big").lower()  # big / captions
        self.emojis = env("EMOJIS", "1") == "1"
        self.sfx = env("SFX", "1") == "1"
        self.max_gap = MAX_GAP
        self.broll = env("BROLL", "1") == "1"
        self.broll_max = max(0, min(6, int(env("BROLL_MAX", "3") or 3)))
        self.pexels_key = env("PEXELS_API_KEY")
        self.vision_model = env("VISION_MODEL", "qwen/qwen3.8-27b")
        self.highlight_color = ""   # свои цвета (из шаблона), пусто = как в стиле
        self.text_color = ""
        self.caption_size = 0
        self.upper = None            # None = как в стиле
        self.words_per_caption = None
        self.hook_seconds = float(env("HOOK_SECONDS", "3") or 3)
        self.reframe = env("REFRAME", "blur").lower()
        self.remove_pauses = env("REMOVE_PAUSES", "1") == "1"
        self.context = env("DEFAULT_CONTEXT")
        self.subtitles = True


# ---------------------------------------------------------------- ffmpeg
def run(cmd, cwd=None):
    p = subprocess.run([str(c) for c in cmd], cwd=cwd, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if p.returncode != 0:
        raise RuntimeError(f"Ошибка {Path(str(cmd[0])).name}:\n{p.stderr[-1500:]}")
    return p.stdout


def check_ffmpeg():
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise RuntimeError(f"Не найден {tool}. Запусти install.bat или установи ffmpeg.")


def probe(path):
    out = run(["ffprobe", "-v", "error", "-show_entries",
               "stream=codec_type,width,height:stream_tags=rotate:"
               "stream_side_data=rotation:format=duration",
               "-of", "json", path])
    d = json.loads(out)
    streams = d.get("streams", [])
    v = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v:
        raise RuntimeError("В файле нет видео.")
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise RuntimeError("В видео нет звука — нечего расшифровывать.")
    w, h = int(v["width"]), int(v["height"])
    rot = 0
    try:
        rot = int(float((v.get("tags") or {}).get("rotate", 0)))
    except ValueError:
        pass
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rot = int(float(sd["rotation"]))
    if abs(rot) % 180 == 90:
        w, h = h, w
    return {"duration": float(d["format"]["duration"]), "w": w, "h": h}


def extract_audio(video, out):
    # чистим звук для распознавания: убираем гул и шум, выравниваем громкость
    run(["ffmpeg", "-y", "-i", video, "-vn",
         "-af", "highpass=f=80,lowpass=f=8000,afftdn=nf=-25,dynaudnorm=f=150:g=15",
         "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "64k", out])
    if out.stat().st_size > 24 * 1024 * 1024:
        raise RuntimeError("Видео слишком длинное для бесплатной расшифровки (больше ~60 минут).")


# ---------------------------------------------------------------- Groq
def groq_call(path, cfg, make_kwargs):
    if not cfg.groq_key:
        raise RuntimeError("Не указан GROQ_API_KEY в settings.env")
    last = ""
    for attempt in range(6):
        kwargs = make_kwargs()
        try:
            r = requests.post(GROQ + path, timeout=300,
                              headers={"Authorization": f"Bearer {cfg.groq_key}"}, **kwargs)
        finally:
            for f in (kwargs.get("files") or {}).values():
                try:
                    f[1].close()
                except Exception:
                    pass
        if r.status_code in (429, 500, 502, 503, 504):
            wait = float(r.headers.get("retry-after") or 0) or 5 * (attempt + 1)
            last = r.text[:300]
            time.sleep(min(wait, 60))
            continue
        if r.status_code >= 400:
            raise RuntimeError(f"Groq {r.status_code}: {r.text[:600]}")
        return r.json()
    raise RuntimeError(f"Groq не отвечает (лимиты?): {last}")


MIXED_PROMPT = "Сәлеметсіз бе! Сегодня расскажу, как это работает. Жақсы, давайте начнём. "


def transcribe(audio, cfg, language=None):
    data = [("model", cfg.whisper_model), ("response_format", "verbose_json"),
            ("temperature", "0"),
            ("timestamp_granularities[]", "word"),
            ("timestamp_granularities[]", "segment")]
    lang = language or cfg.language
    if lang and lang != "mixed":
        data.append(("language", lang))
    vocab = [x for x in [cfg.whisper_prompt] + profile_vocab()
             + list(dict.fromkeys(load_dictionary().values())) if x]
    prompt = (MIXED_PROMPT if lang in ("ru", "mixed", "", None) else "") + ", ".join(vocab)
    if prompt.strip():
        data.append(("prompt", prompt[:800]))
    return groq_call("/audio/transcriptions", cfg, lambda: {
        "data": data, "files": {"file": (audio.name, open(audio, "rb"), "application/octet-stream")}})


def transcribe_text(path, cfg):
    """Голосовое сообщение -> текст (для правок голосом)."""
    data = [("model", cfg.whisper_model), ("response_format", "json"), ("temperature", "0")]
    if cfg.language:
        data.append(("language", cfg.language))
    path = Path(path)
    res = groq_call("/audio/transcriptions", cfg, lambda: {
        "data": data, "files": {"file": (path.name, open(path, "rb"), "application/octet-stream")}})
    return (res.get("text") or "").strip()


HALLUCINATIONS = re.compile(
    r"субтитр|продолжение следует|редактор|корректор|dimatorzok|подписывайтесь на канал|"
    r"спасибо за (просмотр|внимание)\W*$|amara\.org|семкин|егорова", re.I)


def segment_at(segs, t):
    for sg in segs:
        if float(sg["start"]) - 0.05 <= t <= float(sg["end"]) + 0.05:
            return sg
    return None


def judge_segment(sg):
    """ok / hide (неразборчиво — без субтитров) / drop (выдумка распознавания)."""
    text = (sg.get("text") or "").strip()
    nsp = float(sg.get("no_speech_prob") or 0)
    lp = float(sg.get("avg_logprob") or 0)
    cr = float(sg.get("compression_ratio") or 0)
    if HALLUCINATIONS.search(text) and (nsp > 0.3 or lp < -0.6 or len(text.split()) < 8):
        return "drop"
    if (nsp > 0.6 and lp < -0.7) or cr > 2.6:
        return "drop"
    if lp < -1.0:
        return "hide"
    return "ok"


# ---------------------------------------------------------------- словарь и мат
DICT_FILE = BASE / "dictionary.txt"


PREFS_FILE = BASE / "prefs.json"


def load_prefs():
    """Запомненные предпочтения автора: стиль по умолчанию и пожелания словами."""
    try:
        d = json.loads(PREFS_FILE.read_text(encoding="utf-8"))
        return {"style": dict(d.get("style") or {}), "notes": list(d.get("notes") or []),
                "template": d.get("template", "")}
    except Exception:
        return {"style": {}, "notes": [], "template": ""}


def save_prefs(p):
    PREFS_FILE.write_text(json.dumps(p, ensure_ascii=False, indent=1), encoding="utf-8")


def prefs_text():
    p = load_prefs()
    out = ""
    if p["notes"]:
        out += "Постоянные пожелания автора (всегда соблюдай):\n" + "\n".join(f"- {n}" for n in p["notes"]) + "\n"
    if p["style"]:
        out += f"Стиль автора по умолчанию: {json.dumps(p['style'], ensure_ascii=False)}\n"
    return out


def remember(style=None, notes_add=None, notes_remove=None):
    p = load_prefs()
    for k, v in (style or {}).items():
        if k != "fix_words":
            p["style"][k] = v
    for n in notes_add or []:
        n = str(n).strip()
        if n and n not in p["notes"]:
            p["notes"].append(n[:200])
    for n in notes_remove or []:
        p["notes"] = [x for x in p["notes"] if str(n).lower() not in x.lower()]
    save_prefs(p)
    return p


PROFILES_FILE = BASE / "profiles.txt"


def load_profiles():
    """profiles.txt: блоки [ниша] с строками «призыв:», «слова:», «хэштеги:»."""
    if not PROFILES_FILE.exists() and (BASE / "profiles.example.txt").exists():
        shutil.copy(BASE / "profiles.example.txt", PROFILES_FILE)
    profs, cur = [], None
    if PROFILES_FILE.exists():
        for line in PROFILES_FILE.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("[") and line.endswith("]"):
                cur = {"name": line[1:-1].strip()}
                profs.append(cur)
            elif cur is not None and ":" in line:
                k, v = line.split(":", 1)
                cur[k.strip().lower()] = v.strip()
    return profs


def profiles_text():
    profs = load_profiles()
    if not profs:
        return ""
    lines = ["Профили ниш автора (определи нишу по содержанию видео и бери призыв и хэштеги из её профиля):"]
    for p in profs:
        lines.append(f"- {p['name']}: призыв «{p.get('призыв', '')}»; слова: {p.get('слова', '')}; "
                     f"хэштеги: {p.get('хэштеги', '')}")
    return "\n".join(lines) + "\n"


def profile_vocab():
    out = []
    for p in load_profiles():
        out += [x.strip() for x in p.get("слова", "").split(",") if x.strip()]
    return out


def load_dictionary():
    """dictionary.txt: строки «как распозналось = как правильно»."""
    d = {}
    if DICT_FILE.exists():
        for line in DICT_FILE.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                a, b = line.split("=", 1)
                if a.strip() and b.strip():
                    d[a.strip().lower()] = b.strip()
    return d


def add_to_dictionary(fixes):
    d = load_dictionary()
    new = {k: v for k, v in fixes.items() if str(k).strip() and str(k).lower().strip() not in d}
    if new:
        with open(DICT_FILE, "a", encoding="utf-8") as f:
            for k, v in new.items():
                f.write(f"{str(k).strip()} = {str(v).strip()}\n")


MAT = re.compile(
    r"ху[йяеию]|пизд|п[ие]зд[аеуы]|^(за|на|по|у|вы|въ|до|от|отъ|про|съ|раз|разъ|под|подъ|об|недо)?[её]б[аеиоуыёлн]|"
    r"^бля|мудак|мудил|залуп|пид[оа]р|гандон|шлюх|^су(ка|ки|ку|кой|чка|чара)$|^[её]б$", re.I)


def is_mat(word, extra=()):
    w = word.lower().replace("ё", "е").strip(" ,.;:!?—-«»\"'")
    return bool(w) and (bool(MAT.search(w)) or w in extra)


def mask(word):
    core = word.strip(" ,.;:!?—-«»\"'")
    return core[:1] + "*" * max(2, len(core) - 1) if core else word


CLEANUP_PROMPT = """Ты — корректор автоматической расшифровки речи (русский и казахский) для субтитров.
Тебе дают фразы с id. Найди:
1. fixes — слова, распознанные явно неправильно (по смыслу и контексту: названия, бренды, термины ниши, имена).
   Только когда уверен. По одному слову: {"id": 3, "from": "Астона", "to": "Астана"}. "from" — точно как в тексте.
2. unclear — id фраз, которые бессмысленны или похожи на мусор распознавания (их не покажем в субтитрах).
3. profanity — нецензурные слова (мат) на русском и казахском, точно как записаны в тексте.
4. kazakh — id фраз, которые произнесены в основном по-казахски, но записаны неправильно (русскими «похожими» словами
   или бессмыслицей). Мы распознаем их заново на казахском.
Речь бывает на русском и казахском вперемешку. Казахские слова пиши казахской кириллицей (ә, ғ, қ, ң, ө, ұ, ү, һ, і).
Ничего не переписывай ради стиля. Ответ — только JSON: {"fixes": [], "unclear": [], "profanity": [], "kazakh": []}"""


def make_cleanup(phrases, cfg, context):
    lines = "\n".join(f"[{p['id']}] {p['text']}" for p in phrases)
    res = llm_json([{"role": "system", "content": CLEANUP_PROMPT},
                    {"role": "user", "content": f"Контекст автора: {context or 'нет'}\n{profiles_text()}\n{lines}"}], cfg)
    return {"fixes": res.get("fixes") or [], "unclear": res.get("unclear") or [],
            "profanity": [str(x).lower().replace("ё", "е") for x in res.get("profanity") or []],
            "kazakh": res.get("kazakh") or []}


def retranscribe_kazakh(transcript, phrases, ids, audio, work, cfg, say):
    """Казахские фразы распознаём заново с language=kk и подменяем слова."""
    by_id = {p["id"]: p for p in phrases}
    targets = []
    for x in ids:
        try:
            p = by_id.get(int(x))
        except (TypeError, ValueError):
            continue
        if p:
            targets.append(p)
    if not targets:
        return False
    say(f"Распознаю казахскую речь заново ({len(targets[:15])} фраз)...")
    words = list(transcript.get("words") or [])
    changed = False
    for i, p in enumerate(targets[:15]):
        a, b = max(0.0, p["start"] - 0.15), p["end"] + 0.15
        piece = work / f"kk_{i}.mp3"
        run(["ffmpeg", "-y", "-ss", f"{a:.3f}", "-t", f"{b - a:.3f}", "-i", audio,
             "-c:a", "libmp3lame", "-b:a", "64k", piece])
        try:
            res = transcribe(piece, cfg, language="kk")
        except Exception:
            continue
        new = [{"word": w["word"], "start": float(w["start"]) + a, "end": float(w["end"]) + a, "fixed": True}
               for w in res.get("words") or [] if (w.get("word") or "").strip()]
        if not new:
            continue
        words = [w for w in words if not (p["start"] - 0.02 <= (float(w["start"]) + float(w["end"])) / 2 <= p["end"] + 0.02)]
        words += new
        changed = True
    if changed:
        words.sort(key=lambda w: float(w["start"]))
        transcript["words"] = words
    return changed


def apply_cleanup(phrases, words, cleanup):
    """Исправления слов, скрытие неразборчивого, пометка мата."""
    cleanup = cleanup or {}
    by_id = {p["id"]: p for p in phrases}
    dictionary = load_dictionary()
    for fx in cleanup.get("fixes") or []:
        try:
            p = by_id.get(int(fx.get("id")))
        except (TypeError, ValueError, AttributeError):
            continue
        frm, to = str(fx.get("from") or "").strip(), str(fx.get("to") or "").strip()
        if not p or not frm or not to or len(frm.split()) != 1 or len(to.split()) > 2:
            continue
        for w in p["words"]:
            core = w["w"].strip(" ,.;:!?—-«»\"'")
            if core.lower() == frm.lower():
                w["w"] = w["w"].replace(core, to)
    for w in words:
        core = w["w"].strip(" ,.;:!?—-«»\"'")
        if core.lower() in dictionary:
            w["w"] = w["w"].replace(core, dictionary[core.lower()])
    unclear = set()
    for x in cleanup.get("unclear") or []:
        try:
            unclear.add(int(x))
        except (TypeError, ValueError):
            pass
    extra = set(cleanup.get("profanity") or [])
    for p in phrases:
        for w in p["words"]:
            if p["id"] in unclear:
                w["hide"] = True
            w["bad"] = is_mat(w["w"], extra)
        p["text"] = " ".join(w["w"] for w in p["words"])
        if all(w.get("hide") for w in p["words"]):
            p["text"] = "[неразборчиво] " + p["text"]


def build_phrases(tr):
    """Слова с таймкодами -> короткие фразы (до ~7 сек) для выбора хуков."""
    segs = [s for s in (tr.get("segments") or []) if (s.get("text") or "").strip()]
    words = []
    for w in tr.get("words") or []:
        t = (w.get("word") or "").strip()
        if not t:
            continue
        st, en = float(w["start"]), float(w["end"])
        seg = segment_at(segs, (st + en) / 2)
        verdict = "ok" if w.get("fixed") or not seg else judge_segment(seg)
        if verdict == "drop":      # галлюцинация Whisper («Субтитры сделал…» и т.п.)
            continue
        words.append({"w": t, "s": st, "e": en, "hide": verdict == "hide",
                      "filler": bool(FILLER.match(t.strip(" ,.;:!?—-«»\"'")))})
    if not words:  # запасной вариант: равномерно раскидываем слова сегмента
        for s in segs:
            toks = s["text"].split()
            st, en = float(s["start"]), float(s["end"])
            step = (en - st) / max(len(toks), 1)
            for i, t in enumerate(toks):
                if judge_segment(s) != "drop":
                    words.append({"w": t, "s": st + i * step, "e": st + (i + 1) * step,
                                  "hide": judge_segment(s) == "hide"})
    words.sort(key=lambda x: x["s"])
    if not words:
        raise RuntimeError("В видео не распознана речь.")

    seg_ends = sorted(float(s["end"]) for s in segs)
    phrases, cur = [], []

    def close():
        if cur:
            pid = len(phrases)
            for x in cur:
                x["pid"] = pid
            phrases.append({"id": pid, "start": cur[0]["s"], "end": cur[-1]["e"],
                            "text": " ".join(x["w"] for x in cur), "words": list(cur)})
            cur.clear()

    for i, w in enumerate(words):
        if cur:
            gap = w["s"] - cur[-1]["e"]
            dur = cur[-1]["e"] - cur[0]["s"]
            punct = bool(re.search(r"[.!?…]$", cur[-1]["w"]))
            seg_break = any(cur[-1]["e"] - 0.05 <= e <= w["s"] + 0.05 for e in seg_ends)
            if gap > 0.8 or (dur > 4 and (punct or gap > 0.35 or seg_break)) or dur > 9 \
                    or (seg_break and dur > 1.5):
                close()
        cur.append(w)
    close()
    return phrases, words


SYSTEM_PROMPT = """Ты — сильный монтажёр коротких вертикальных видео (Reels, TikTok, Shorts) для бизнеса в Казахстане.
Тебе дают расшифровку одного длинного видео, разбитую на фразы с id и таймкодами.
Задача: собрать из него {n} РАЗНЫХ коротких роликов. У каждого ролика свой тип хука:
- "quote": самая цепляющая фраза из середины или конца ставится в самое начало (hook_segments), дальше ролик по порядку.
- "question": на экране текст-вопрос, который бьёт в интерес или боль зрителя; hook_segments пустой, ролик начинается с самого сильного места.
- "result": сначала результат, итог, цифра или доказательство (hook_segments), потом как к нему пришли.
- "short": короткая версия 15–25 секунд, только самое сильное, быстрый темп.
- "pain": текст на экране про проблему зрителя, затем решение.
Используй разные типы, по одному на ролик (если роликов больше пяти — повторяй типы с другими фразами).
Рабочие формулы текстовых хуков (адаптируй под видео, не копируй дословно):
«Не делай X, пока не посмотришь», «Ошибка, которую делают 90%…», «Как я …за N дней», «Вот почему …»,
«Это никто не говорит про …», «X или Y? Ответ удивит», «Сколько стоит … на самом деле», «Я проверил … — результат».

Правила:
1. Используй только id фраз из расшифровки.
2. hook_segments — 0–2 фразы, которые идут первыми (в сумме до 6 секунд).
3. body_segments — id по возрастанию, без фраз из hook_segments. Выкидывай воду, повторы, оговорки, неудачные дубли.
4. Ролик должен быть законченным и понятным по схеме: хук → проблема → решение → доказательство → призыв к действию. Если в видео есть призыв (написать, позвонить, подписаться) — он в конце.
5. Короче — лучше. Обычно 20–40 секунд, вариант "short" — 12–20 секунд, никогда не длиннее 50 секунд.
   Выбирай длину по содержанию: если мысль укладывается в 20 секунд — не растягивай.
6. hook_text — текст на экране первые секунды: до 7 слов, на языке видео, без эмодзи и хэштегов. Он должен цеплять и не повторять дословно первую фразу.
7. post_caption — подпись к публикации: 1–3 коротких предложения и 3–5 хэштегов. Если автор дал CTA или кодовое слово — используй его.
8. name — 2–4 слова, чем этот вариант отличается.
9. keywords — 3–6 ключевых слов из речи (как они звучат в расшифровке): продукт, выгода, цифры. Они будут подсвечены цветом в субтитрах.
10. score — оценка вирусного потенциала от 1 до 10, why — одна короткая фраза, почему такая оценка.
11. callouts — 0–3 «инфографики»: крупная надпись поверх видео, когда звучит цифра, факт или главная выгода.
    {{"phrase_id": 5, "text": "200 СЕМЕЙ"}} — до 3 слов, только для фраз из этого ролика. Не ставь на первую фразу.
12. cta_text — короткий призыв на экране в конце (до 6 слов), например «Пиши ЗЕЛЕНЬ в директ». Пусто, если призыва нет.
13. emojis — 0–3 эмодзи, которые всплывают над субтитрами в важный момент: {{"phrase_id": 5, "emoji": "🔥"}}.
    Только из списка: {emoji_list}. Не на каждой фразе — только где усиливает смысл.
14. broll — 0–3 перебивки: на 1–2,5 секунды вместо лица показываем видео по теме, голос продолжает звучать.
    {{"phrase_id": 8, "query": "fresh microgreens close up", "file": ""}}. query — поиск стокового видео НА АНГЛИЙСКОМ,
    2–4 слова, конкретно и визуально. Если подходит свой ролик автора из списка — укажи его имя в file.
    Ставь там, где автор говорит о том, что можно показать (продукт, процесс, результат, место). Не на первой фразе,
    не на эмоциональных моментах, где важно лицо.
{own_broll}
Фразы с пометкой [неразборчиво] лучше не использовать.

Ответ — только JSON без пояснений:
{{"variants":[{{"name":"...","hook_type":"quote","hook_text":"...","hook_segments":[12],"body_segments":[0,1,2,5],"post_caption":"...","keywords":["..."],"score":8,"why":"...","callouts":[{{"phrase_id":5,"text":"..."}}],"cta_text":"...","emojis":[{{"phrase_id":7,"emoji":"🔥"}}],"broll":[{{"phrase_id":8,"query":"...","file":""}}]}}]}}"""


def parse_json(text):
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        if "{" not in text:
            raise ValueError("пустой ответ (нейросеть не уложилась)" if not text else "нет JSON в ответе")
        m = re.search(r"\{.*", text, re.S)  # ответ обрезан — попробуем починить
    try:
        return json.loads(m.group(0))
    except json.JSONDecodeError:
        try:  # чиним мелкие ошибки: пропущенные запятые, кавычки, обрезанный конец
            from json_repair import repair_json
            fixed = repair_json(m.group(0), return_objects=True)
            if isinstance(fixed, dict) and fixed:
                return fixed
        except ImportError:
            pass
        raise


def make_plan(phrases, duration, cfg, context):
    lines = "\n".join(f"[{p['id']}] {p['start']:.1f}–{p['end']:.1f}с: {p['text']}" for p in phrases)
    user = (f"Контекст от автора (ниша, CTA, пожелания): {context or 'нет'}\n"
            f"{profiles_text()}{prefs_text()}"
            f"Длительность исходника: {duration:.0f} сек\n"
            f"Нужно роликов: {cfg.variants}\n\nРасшифровка:\n{lines}")
    own = own_broll()
    own_txt = ("    Свои ролики автора: " + ", ".join(own[:60])) if own else "    Своих роликов у автора пока нет."
    def ask(n, extra=""):
        messages = [{"role": "system", "content": SYSTEM_PROMPT.format(
            n=n, emoji_list=" ".join(EMOJI_LIST), own_broll=own_txt)},
                    {"role": "user", "content": user.replace(f"Нужно роликов: {cfg.variants}", f"Нужно роликов: {n}")
                     + extra}]
        return llm_json(messages, cfg, effort="medium")

    try:
        plan = ask(cfg.variants)
        if (plan.get("variants") or []):
            return plan
    except Exception:
        pass
    # запасной путь: по одному ролику — короткие ответы почти не ломаются
    variants, kinds, last_err = [], ["quote", "question", "result", "short", "pain"], None
    for i in range(cfg.variants):
        kind = kinds[i % len(kinds)]
        try:
            v = ask(1, f"\n\nСделай ОДИН ролик с хуком типа \"{kind}\".")
            variants += (v.get("variants") or [])[:1]
        except Exception as ex:
            last_err = ex
    if not variants and last_err:
        raise last_err
    return {"variants": variants}


def llm_json(messages, cfg, effort=None):
    errors = []
    for model in [m for m in (cfg.llm_model, cfg.llm_fallback) if m]:
        for json_mode, use_effort in ((False, True), (True, True), (False, False)):
            body = {"model": model, "messages": messages, "temperature": 0.5,
                    "max_completion_tokens": 16000}
            if json_mode:
                body["response_format"] = {"type": "json_object"}
            if use_effort and "gpt-oss" in model:
                # размышления тоже тратят лимит ответа — для больших ответов думаем умеренно
                body["reasoning_effort"] = effort or "medium"
                body["include_reasoning"] = False
            try:
                res = groq_call("/chat/completions", cfg, lambda: {"json": body})
                return parse_json(res["choices"][0]["message"]["content"])
            except Exception as ex:  # пробуем без json-режима / запасную модель
                errors.append(f"{model}: {ex}")
    raise RuntimeError("Не удалось получить план от нейросети:\n" + "\n".join(errors)[-800:])


def to_ids(xs, ids):
    out = []
    for x in xs or []:
        try:
            x = int(x)
        except (TypeError, ValueError):
            continue
        if x in ids and x not in out:
            out.append(x)
    return out


def clean_keywords(xs):
    if isinstance(xs, str):
        xs = re.split(r"[,;]", xs)
    return [str(x).strip()[:30] for x in (xs or []) if str(x).strip()][:8]


def clean_callouts(xs, ids):
    out = []
    for c in xs or []:
        if not isinstance(c, dict):
            continue
        try:
            pid = int(c.get("phrase_id"))
        except (TypeError, ValueError):
            continue
        text = str(c.get("text") or "").strip()[:30]
        if pid in ids and text:
            out.append({"phrase_id": pid, "text": text})
    return out[:3]


EMOJI_DIR = BASE / "emoji"


def emoji_file(e):
    code = "-".join(f"{ord(c):x}" for c in str(e) if ord(c) != 0xFE0F)
    f = EMOJI_DIR / f"{code}.png"
    return f if f.exists() else None


EMOJI_LIST = [chr(int(p.stem.split("-")[0], 16)) + ("\ufe0f" if p.stem in ("2764", "1f6e0", "26a0") else "")
              for p in sorted(EMOJI_DIR.glob("*.png"))] if EMOJI_DIR.exists() else []


def clean_emojis(xs, ids):
    out = []
    for c in xs or []:
        if not isinstance(c, dict):
            continue
        try:
            pid = int(c.get("phrase_id"))
        except (TypeError, ValueError):
            continue
        if pid in ids and emoji_file(c.get("emoji")):
            out.append({"phrase_id": pid, "emoji": str(c["emoji"])})
    return out[:4]


def clean_score(x):
    try:
        return max(1, min(10, int(round(float(x)))))
    except (TypeError, ValueError):
        return None


def clean_plan(plan, phrases, cfg):
    ids = {p["id"] for p in phrases}

    result = []
    for v in (plan or {}).get("variants", [])[:cfg.variants]:
        hook = to_ids(v.get("hook_segments"), ids)[:2]
        body = sorted(i for i in to_ids(v.get("body_segments"), ids) if i not in hook)
        if not body and not hook:
            continue
        result.append({
            "name": str(v.get("name") or v.get("hook_type") or "вариант")[:60],
            "hook_type": str(v.get("hook_type") or ""),
            "hook_text": str(v.get("hook_text") or "").strip()[:80],
            "caption": str(v.get("post_caption") or "").strip(),
            "sequence": hook + body,
            "keywords": clean_keywords(v.get("keywords")),
            "score": clean_score(v.get("score")),
            "why": str(v.get("why") or "").strip()[:150],
            "callouts": clean_callouts(v.get("callouts"), ids),
            "cta_text": str(v.get("cta_text") or "").strip()[:60],
            "emojis": clean_emojis(v.get("emojis"), ids),
            "broll": clean_broll(v.get("broll"), ids),
        })
    if not result:
        result = [{"name": "полная версия", "hook_type": "", "hook_text": "", "caption": "",
                   "sequence": sorted(ids)}]
    return result


# ---------------------------------------------------------------- монтаж
def build_pieces(sequence, phrases, duration, cfg):
    """Фразы -> куски исходника [начало, конец], паузы внутри вырезаются."""
    by_id = {p["id"]: p for p in phrases}
    raw = []
    for pid in sequence:
        p = by_id[pid]
        ws = [w for w in p["words"] if not w.get("filler")] or p["words"]
        if cfg.remove_pauses and ws:
            groups = [[ws[0]]]
            for prev, w in zip(ws, ws[1:]):
                skipped = any(x.get("filler") and prev["e"] <= x["s"] < w["s"] for x in p["words"])
                if w["s"] - groups[-1][-1]["e"] > cfg.max_gap or skipped:
                    groups.append([w])
                else:
                    groups[-1].append(w)
            for g in groups:
                raw.append([g[0]["s"] - PAD_IN, g[-1]["e"] + PAD_OUT])
        else:
            raw.append([p["start"] - PAD_IN, p["end"] + PAD_OUT])
    pieces = []
    for a, b in raw:
        a, b = max(0.0, a), min(duration, b)
        if b - a < 0.15:
            continue
        if pieces and pieces[-1][0] <= a <= pieces[-1][1] + 0.08:
            pieces[-1][1] = max(pieces[-1][1], b)  # соседние куски склеиваем
        else:
            pieces.append([a, b])
    return pieces


def _ass_time(t):
    t = max(0.0, t)
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def ass_escape(s):
    return s.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ")


def wrap(text, width=16):
    lines, cur = [], ""
    for word in text.split():
        if cur and len(cur) + 1 + len(word) > width:
            lines.append(cur)
            cur = word
        else:
            cur = f"{cur} {word}".strip()
    if cur:
        lines.append(cur)
    return "\\N".join(ass_escape(x) for x in lines)


# Стили субтитров. Шрифты лежат в папке fonts (поддерживают казахские буквы).
# Цвета в формате ASS: &HBBGGRR&
PRESETS = {
    "hormozi": {"font": "Montserrat Black", "size": 84, "words": 3, "upper": True,
                "color": "&HFFFFFF&", "active": "&H00D7FF&", "key": "&H5AFF3C&",
                "outline": 8, "shadow": 3, "pop": 112},
    "fun": {"font": "Rubik Black", "size": 92, "words": 2, "upper": True,
            "color": "&HFFFFFF&", "active": "&H5AFF3C&", "key": "&H00D7FF&",
            "outline": 10, "shadow": 5, "pop": 122},
    "clean": {"font": "Montserrat ExtraBold", "size": 70, "words": 4, "upper": False,
              "color": "&HC8C8C8&", "active": "&HFFFFFF&", "key": "&H00D7FF&",
              "outline": 4, "shadow": 2, "pop": 105},
}
MONEY_WORDS = {"тенге", "тг", "₸", "%", "процентов", "процента", "рублей", "долларов", "млн", "тыс"}


def look_for(cfg):
    look = dict(PRESETS.get(cfg.preset) or PRESETS["hormozi"])
    if cfg.font and cfg.font.lower() != "arial":
        look["font"] = cfg.font
    if cfg.upper is not None:
        look["upper"] = cfg.upper
    if cfg.words_per_caption:
        look["words"] = cfg.words_per_caption
    if cfg.highlight_color:
        look["active"] = hex_to_ass(cfg.highlight_color) or look["active"]
    if cfg.text_color:
        look["color"] = hex_to_ass(cfg.text_color) or look["color"]
    if cfg.caption_size:
        look["size"] = cfg.caption_size
    return look


def hex_to_ass(h):
    """#RRGGBB -> &HBBGGRR&"""
    h = str(h).strip().lstrip("#")
    if not re.fullmatch(r"[0-9a-fA-F]{6}", h):
        return None
    return f"&H{h[4:6]}{h[2:4]}{h[0:2]}&".upper()


def _stem(w):
    w = w.lower().strip(" ,.;:!?—-«»\"'")
    return w[:max(4, len(w) - 2)] if len(w) > 4 else w


def make_ass(pieces, words, hook_text, total, cfg, path, fixes=None, keywords=None,
             callouts=None, cta_text="", emojis=None, broll=None):
    """Пишет файл субтитров. Возвращает отрезки [начало, конец] с матом — их запикиваем.
    Все времена — в ускоренном ролике (делим на cfg.speed)."""
    sp = cfg.speed

    def ass_time(t):
        return _ass_time(t / sp)
    look = look_for(cfg)
    fixes = {str(k).lower().strip(): str(v) for k, v in (fixes or {}).items() if str(k).strip()}
    key_stems = {_stem(k) for kw in (keywords or []) for k in str(kw).split() if len(k) > 2}

    # слова исходника -> время в новом ролике
    out_words, t0, bleeps = [], 0.0, []
    for a, b in pieces:
        for w in words:
            mid = (w["s"] + w["e"]) / 2
            if a <= mid <= b:
                s = t0 + max(0.0, w["s"] - a)
                e = t0 + min(b, w["e"]) - a
                txt = w["w"].strip(" ,.;:—-«»\"")
                txt = fixes.get(txt.lower(), txt)
                if w.get("bad"):
                    bleeps.append([s, max(e, s + 0.15)])
                    txt = mask(txt)
                if txt:
                    low = txt.lower()
                    is_key = bool(re.search(r"\d", txt)) or low in MONEY_WORDS or _stem(txt) in key_stems
                    out_words.append({"w": txt.upper() if look["upper"] else txt, "s": s,
                                      "e": max(e, s + 0.05), "key": is_key and not w.get("bad"),
                                      "hide": bool(w.get("hide")), "pid": w.get("pid"),
                                      "end": bool(re.search(r"[.!?…]$", w["w"].strip()))})
        t0 += b - a

    chunks, cur = [], []
    max_chars = 15 if look["size"] >= 80 else 20
    for w in [x for x in out_words if not x["hide"]]:  # неразборчивое не подписываем
        if cur and (len(cur) >= look["words"]
                    or sum(len(x["w"]) + 1 for x in cur) + len(w["w"]) > max_chars
                    or w["s"] - cur[-1]["e"] > 0.3
                    or cur[-1]["end"]):
            chunks.append(cur)
            cur = []
        cur.append(w)
    if cur:
        chunks.append(cur)
    if not cfg.subtitles:
        chunks = []

    events, pop = [], look["pop"]
    for ci, ch in enumerate(chunks):
        end = ch[-1]["e"]
        if ci + 1 < len(chunks) and chunks[ci + 1][0]["s"] - end < 0.35:
            end = chunks[ci + 1][0]["s"]
        for k, w in enumerate(ch):
            s = ch[0]["s"] if k == 0 else w["s"]
            e = end if k == len(ch) - 1 else ch[k + 1]["s"]
            if e - s < 0.02:
                continue
            parts = []
            for j, x in enumerate(ch):
                t = ass_escape(x["w"])
                if j == k:   # слово, которое звучит сейчас: цвет + увеличение
                    col = look["key"] if x["key"] else look["active"]
                    parts.append(f"{{\\c{col}\\fscx{pop}\\fscy{pop}}}{t}{{\\c{look['color']}\\fscx100\\fscy100}}")
                elif x["key"]:
                    parts.append(f"{{\\c{look['key']}}}{t}{{\\c{look['color']}}}")
                else:
                    parts.append(t)
            intro = "{\\fscx80\\fscy80\\t(0,90,\\fscx100\\fscy100)}" if k == 0 else ""
            events.append(f"Dialogue: 0,{ass_time(s)},{ass_time(e)},Sub,,0,0,0,,{intro}{' '.join(parts)}")

    sfx, emoji_events = [], []
    hook_on = bool(hook_text) and cfg.hook_style != "none"
    if hook_on:
        hook_end = min(cfg.hook_seconds * sp, total)
        style = "HookCap" if cfg.hook_style == "captions" else "Hook"
        events.append(f"Dialogue: 1,{ass_time(0)},{ass_time(hook_end)},{style},,0,0,0,,"
                      "{\\fad(120,200)\\fscx85\\fscy85\\t(0,140,\\fscx100\\fscy100)}"
                      + wrap(hook_text.upper() if look["upper"] else hook_text))
        sfx.append(["whoosh", max(0.0, hook_end - 0.25)])

    cta_start = max(total - 3.0 * sp, total * 0.7) if (cfg.cta_card and cta_text and total > 6) else None

    # инфографика: крупная надпись, пока звучит фраза
    if cfg.callouts:
        for c in callouts or []:
            ws = [x for x in out_words if x["pid"] == c["phrase_id"]]
            if not ws:
                continue
            cs = max(ws[0]["s"], cfg.hook_seconds * sp if hook_on else 0)
            ce = min(ws[-1]["e"] + 0.3, cs + 2.5)
            if cta_start is not None:
                ce = min(ce, cta_start - 0.1)  # не налезаем на призыв
            if ce - cs < 0.6:
                continue
            style = "CalloutCap" if cfg.callout_style == "captions" else "Callout"
            anim = ("{\\fad(60,150)\\fscx40\\fscy40\\t(0,140,\\fscx110\\fscy110)\\t(140,240,\\fscx100\\fscy100)}"
                    if style == "CalloutCap" else
                    "{\\fad(60,150)\\frz-4\\fscx30\\fscy30\\t(0,140,\\fscx118\\fscy118)\\t(140,240,\\fscx100\\fscy100)}")
            txt = c["text"].upper() if look["upper"] or style == "Callout" else c["text"]
            events.append(f"Dialogue: 2,{ass_time(cs)},{ass_time(ce)},{style},,0,0,0,,{anim}" + wrap(txt, 12))
            sfx.append(["pop", cs])

    # эмодзи над субтитрами
    if cfg.emojis:
        for em in emojis or []:
            ws = [x for x in out_words if x["pid"] == em["phrase_id"]]
            f = emoji_file(em.get("emoji"))
            if not ws or not f:
                continue
            es = max(ws[0]["s"], cfg.hook_seconds * sp if hook_on else 0)
            ee = min(es + 1.4 * sp, ws[-1]["e"] + 0.4, total)
            if cta_start is not None:
                ee = min(ee, cta_start - 0.1)
            if ee - es < 0.5:
                continue
            emoji_events.append([str(f), es / sp, ee / sp])
            sfx.append(["pop", es])

    # перебивки (B-roll): вместо лица, пока звучит фраза
    broll_events = []
    if cfg.broll:
        for br in broll or []:
            ws = [x for x in out_words if x["pid"] == br["phrase_id"]]
            if not ws:
                continue
            bs = max(ws[0]["s"], cfg.hook_seconds * sp if hook_on else 0.5)
            be = min(ws[-1]["e"], bs + 2.5 * sp, total - 0.3)
            if cta_start is not None:
                be = min(be, cta_start - 0.1)
            if broll_events and bs < broll_events[-1][2] * sp + 1.0:  # не подряд
                continue
            if be - bs < 0.8 * sp:
                continue
            broll_events.append([br["path"], bs / sp, be / sp])
            sfx.append(["whoosh", max(0.0, bs - 0.12)])

    # призыв в конце
    if cta_start is not None:
        events.append(f"Dialogue: 3,{ass_time(cta_start)},{ass_time(total)},CTA,,0,0,0,,"
                      "{\\fad(150,0)\\fscx60\\fscy60\\t(0,160,\\fscx105\\fscy105)\\t(160,260,\\fscx100\\fscy100)}"
                      + wrap(cta_text.upper(), 18) + "\\N↓")
        sfx.append(["whoosh", max(0.0, cta_start - 0.15)])

    align, margin = (5, 0) if cfg.position == "center" else (2, 560)
    f, color = look["font"], look["color"].replace("&H", "&H00")
    hl = look["active"].replace("&H", "&H00")
    big = int(look["size"] * 1.3)
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Sub,{f},{look['size']},{color},{color},&H00000000,&H90000000,0,0,0,0,100,100,0,0,1,{look['outline']},{look['shadow']},{align},70,70,{margin},1
Style: Hook,{f},74,&H00000000,&H00000000,&H0000D7FF,&H0000D7FF,0,0,0,0,100,100,0,0,3,24,0,8,90,90,330,1
Style: HookCap,{f},{look['size']},{color},{color},&H00000000,&H90000000,0,0,0,0,100,100,0,0,1,{look['outline']},{look['shadow']},8,80,80,330,1
Style: Callout,{f},116,&H0000D7FF,&H0000D7FF,&H00000000,&HA0000000,0,0,0,0,100,100,0,0,1,10,6,8,80,80,470,1
Style: CalloutCap,{f},{big},{hl},{hl},&H00000000,&H90000000,0,0,0,0,100,100,0,0,1,{look['outline'] + 2},{look['shadow']},8,80,80,470,1
Style: CTA,Montserrat Black,76,&H00FFFFFF,&H00FFFFFF,&H0046B400,&H0046B400,0,0,0,0,100,100,0,0,3,22,0,5,100,100,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return {"bleeps": [[a / sp, b / sp] for a, b in bleeps],
            "emojis": emoji_events,
            "broll": broll_events,
            "sfx": [[k, t / sp] for k, t in sfx] if cfg.sfx else []}


def reframe_filter(info, cfg, zoom=False):
    ratio = info["w"] / info["h"]
    fill = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}"
    if ratio <= 0.6 or cfg.reframe == "crop":
        chain = f"[0:v]{fill}"
    else:  # горизонтальное/квадратное видео: размытый фон + видео по центру
        chain = (f"[0:v]split=2[m][b];[b]scale=270:480:force_original_aspect_ratio=increase,"
                 f"crop=270:480,boxblur=8:2,scale={W}:{H}[bg];[m]scale={W}:-2[fg];"
                 f"[bg][fg]overlay=(W-w)/2:(H-h)/2")
    if zoom:  # приближение на каждой второй склейке — так джамп-каты выглядят задуманными
        zw, zh = round(W * 1.1 / 2) * 2, round(H * 1.1 / 2) * 2
        chain += f",scale={zw}:{zh},crop={W}:{H}:{(zw - W) // 2}:{int((zh - H) * 0.35)}"
    return chain + ",fps=30,setsar=1,format=yuv420p[v]"


# ---------------------------------------------------------------- B-roll
BROLL_DIR = BASE / "broll"          # свои ролики: имя файла = что на нём («микрозелень_крупно.mp4»)
BROLL_CACHE = BASE / "broll_cache"  # скачанные с Pexels
VIDEO_EXT = (".mp4", ".mov", ".m4v", ".webm", ".mkv")


def own_broll():
    return sorted(p.name for p in BROLL_DIR.glob("*") if p.suffix.lower() in VIDEO_EXT) if BROLL_DIR.exists() else []


def pexels_fetch(query, cfg):
    """Ищет вертикальное видео на Pexels, скачивает в кэш. Возвращает (путь, автор) или (None, "")."""
    if not cfg.pexels_key or not query:
        return None, ""
    BROLL_CACHE.mkdir(exist_ok=True)
    key = re.sub(r"[^\w]+", "_", query.lower(), flags=re.U).strip("_")[:60]
    cached = BROLL_CACHE / f"{key}.mp4"
    meta = BROLL_CACHE / f"{key}.txt"
    if cached.exists() and cached.stat().st_size > 10000:
        return cached, meta.read_text(encoding="utf-8") if meta.exists() else ""
    data = None
    for url in ("https://api.pexels.com/videos/search", "https://api.pexels.com/v1/videos/search"):
        try:
            r = requests.get(url, headers={"Authorization": cfg.pexels_key}, timeout=30,
                             params={"query": query, "orientation": "portrait", "per_page": 8, "size": "medium"})
            if r.status_code == 200:
                data = r.json()
                break
        except Exception:
            continue
    best, author = None, ""
    for v in (data or {}).get("videos") or []:
        if float(v.get("duration") or 0) < 2:
            continue
        files = [f for f in v.get("video_files") or [] if f.get("file_type") == "video/mp4" and f.get("link")]
        files = [f for f in files if (f.get("height") or 0) >= (f.get("width") or 0)] or files
        files.sort(key=lambda f: abs((f.get("height") or 0) - 1920))  # ближе к 1080x1920, без лишних 4K
        if files:
            best, author = files[0]["link"], (v.get("user") or {}).get("name", "")
            break
    if not best:
        return None, ""
    try:
        with requests.get(best, stream=True, timeout=120) as r:
            r.raise_for_status()
            tmp = cached.with_suffix(".part")
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
            os.replace(tmp, cached)
        meta.write_text(author, encoding="utf-8")
        return cached, author
    except Exception:
        return None, ""


def resolve_broll(items, cfg, say=None):
    """Пункты плана -> [{"phrase_id", "path"}] + список авторов для подписи."""
    out, credits = [], []
    own = {n.lower(): n for n in own_broll()}
    for it in (items or [])[:cfg.broll_max]:
        path = None
        name = str(it.get("file") or "").strip()
        if name and name.lower() in own:
            path = BROLL_DIR / own[name.lower()]
        elif it.get("query"):
            if say:
                say(f"Ищу перебивку: {it['query']}")
            path, author = pexels_fetch(it["query"], cfg)
            if path and author:
                credits.append(author)
        if path:
            out.append({"phrase_id": it["phrase_id"], "path": str(path)})
    return out, credits


def clean_broll(xs, ids):
    out = []
    own = {n.lower() for n in own_broll()}
    for c in xs or []:
        if not isinstance(c, dict):
            continue
        try:
            pid = int(c.get("phrase_id"))
        except (TypeError, ValueError):
            continue
        q = str(c.get("query") or "").strip()[:60]
        f = str(c.get("file") or "").strip()
        if f.lower() not in own:
            f = ""
        if pid in ids and (q or f):
            out.append({"phrase_id": pid, "query": q, "file": f})
    return out[:6]


def pick_music(idx):
    folder = BASE / "music"
    files = sorted(p for p in folder.glob("*") if p.suffix.lower() in (".mp3", ".m4a", ".wav", ".aac", ".ogg")) \
        if folder.exists() else []
    return files[(idx - 1) % len(files)] if files else None


def render_variant(src, info, pieces, ass_name, out_path, work, idx, progress, cfg, fx=None):
    list_lines = []
    for i, (a, b) in enumerate(pieces):
        name = f"v{idx}_p{i:03d}.mkv"
        frames = max(1, round((b - a) * 30))
        d = frames / 30  # длина ровно в кадрах, чтобы звук не уезжал
        vf = reframe_filter(info, cfg, zoom=cfg.zoom_cuts and i % 2 == 1)
        run(["ffmpeg", "-y", "-ss", f"{a:.3f}", "-t", f"{d + 0.2:.3f}", "-i", src,
             "-filter_complex", vf, "-map", "[v]", "-map", "0:a:0", "-frames:v", str(frames),
             "-af", f"aresample=48000,apad=whole_dur={d:.4f},atrim=end={d:.4f}",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
             "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2", name], cwd=work)
        list_lines.append(f"file '{name}'")
        if progress and i % 8 == 0:
            progress(f"Ролик {idx}: монтаж {i * 100 // len(pieces)}%")
    (work / f"v{idx}_list.txt").write_text("\n".join(list_lines) + "\n", encoding="utf-8")

    fonts = work / "fonts"
    if not fonts.exists() and (BASE / "fonts").exists():
        shutil.copytree(BASE / "fonts", fonts)
    sp = cfg.speed
    total = sum(b - a for a, b in pieces) / sp

    fx = fx or {}
    bleeps, emojis, sfx = fx.get("bleeps") or [], fx.get("emojis") or [], fx.get("sfx") or []
    brolls = fx.get("broll") or []
    inputs = ["-f", "concat", "-safe", "0", "-i", f"v{idx}_list.txt"]
    n_in = 1
    music = pick_music(idx) if cfg.music else None
    music_in = None
    if music:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        music_in, n_in = n_in, n_in + 1

    # --- видео: скорость, субтитры, эмодзи, полоска прогресса
    speed_v = f"setpts=PTS/{sp:.3f},fps=30" if sp > 1.001 else "null"
    fc = f"[0:v]{speed_v}[b0]"
    last = "b0"
    for j, (clip, a, b) in enumerate(brolls):  # перебивки — под субтитрами
        inputs += ["-ss", "0", "-t", f"{b - a + 0.5:.3f}", "-i", clip]
        fc += (f";[{n_in}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},setsar=1,fps=30,"
               f"scale={int(W * 1.06)}:{int(H * 1.06)},crop={W}:{H},"
               f"setpts=PTS-STARTPTS+{a:.3f}/TB[br{j}];"
               f"[{last}][br{j}]overlay=enable='between(t,{a:.3f},{b:.3f})':eof_action=pass[b{j + 1}]")
        last, n_in = f"b{j + 1}", n_in + 1
    fc += f";[{last}]subtitles={ass_name}:fontsdir=fonts[s0]"
    last = "s0"
    ey = (H // 2 - 330) if cfg.position == "center" else (H - 560 - 330)
    for j, (png, a, b) in enumerate(emojis):
        inputs += ["-loop", "1", "-framerate", "30", "-t", f"{total:.3f}", "-i", png]
        fc += (f";[{n_in}:v]scale=200:-1,format=rgba,fade=in:st={a:.3f}:d=0.12:alpha=1,"
               f"fade=out:st={max(a, b - 0.15):.3f}:d=0.15:alpha=1[e{j}];"
               f"[{last}][e{j}]overlay=x=(W-w)/2:y='{ey}+60*max(0\\,1-(t-{a:.3f})/0.18)':"
               f"enable='between(t,{a:.3f},{b:.3f})':eof_action=pass[s{j + 1}]")
        last, n_in = f"s{j + 1}", n_in + 1
    if cfg.progress_bar:
        fc += (f";color=c=0xFFD700:s={W}x14:r=30[bar];"
               f"[{last}][bar]overlay=x='-w+w*t/{total:.3f}':y=H-h:shortest=1[vb]")
        last = "vb"
    fc += f";[{last}]null[v]"

    # --- звук: скорость, мат, громкость, звуковые эффекты, музыка
    fc += ";[0:a]" + (f"atempo={sp:.3f}," if sp > 1.001 else "") + "aresample=48000"
    if bleeps and cfg.censor in ("beep", "mute"):
        # глушим до loudnorm: после него время кадров звука сбивается
        cond = "+".join(f"between(t,{a - 0.03:.3f},{b + 0.03:.3f})" for a, b in bleeps)
        fc += f",volume=0:enable='{cond}'"
    fc += ",loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo[vo]"
    mix = ["vo"]
    if bleeps and cfg.censor == "beep":
        cond = "+".join(f"between(t,{a - 0.03:.3f},{b + 0.03:.3f})" for a, b in bleeps)
        fc += (";sine=frequency=1000:sample_rate=48000,aformat=channel_layouts=stereo,volume=1.6,"
               f"volume=0:enable='not({cond})',atrim=end={total:.3f}[bp]")
        mix.append("bp")
    for k, (kind, t) in enumerate(sfx[:12]):
        ms = int(max(0.0, t) * 1000)
        if kind == "pop":
            src_f = "sine=frequency=880:sample_rate=48000:duration=0.09,afade=t=out:st=0.01:d=0.08,volume=1.4"
        else:
            src_f = ("anoisesrc=duration=0.45:color=pink:sample_rate=48000:amplitude=0.6,"
                     "bandpass=f=1800:w=1600,afade=t=in:d=0.2,afade=t=out:st=0.2:d=0.25,volume=0.9")
        fc += f";{src_f},aformat=channel_layouts=stereo,adelay=delays={ms}:all=1[fx{k}]"
        mix.append(f"fx{k}")
    if len(mix) > 1:
        fc += ";" + "".join(f"[{m}]" for m in mix) + f"amix=inputs={len(mix)}:duration=first:normalize=0[vm]"
        voice = "vm"
    else:
        voice = "vo"
    if music_in is not None:
        fc += (f";[{voice}]asplit=2[voice][sc];[{music_in}:a]aresample=48000,aformat=channel_layouts=stereo,"
               f"volume={cfg.music_volume:.3f}[m];"
               "[m][sc]sidechaincompress=threshold=0.02:ratio=10:attack=15:release=350[md];"
               "[voice][md]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")
    else:
        fc += f";[{voice}]alimiter=limit=0.97[a]"
    run(["ffmpeg", "-y", *inputs, "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-t", f"{total:.3f}",
         "-movflags", "+faststart", out_path.name], cwd=work)
    for i in range(len(pieces)):
        (work / f"v{idx}_p{i:03d}.mkv").unlink(missing_ok=True)


def safe_name(s):
    s = re.sub(r"[^\w\- ]+", "", s, flags=re.U).strip().replace(" ", "_")
    return s[:40] or "variant"


FONTS = ("Montserrat Black", "Montserrat ExtraBold", "Rubik Black", "Rubik ExtraBold")
PACES = {"natural": (0.45, 1.0), "fast": (0.32, 1.1), "extra": (0.2, 1.2)}  # темп: пауза, ускорение


def apply_style(cfg, style):
    c = copy.copy(cfg)
    st = style or {}
    try:
        if "subtitles" in st:
            c.subtitles = bool(st["subtitles"])
        if "uppercase" in st:
            c.upper = bool(st["uppercase"])
        if "words_per_caption" in st:
            c.words_per_caption = max(1, min(6, int(st["words_per_caption"])))
        if "hook_seconds" in st:
            c.hook_seconds = max(0.5, min(10.0, float(st["hook_seconds"])))
        if "remove_pauses" in st:
            c.remove_pauses = bool(st["remove_pauses"])
        if str(st.get("preset", "")).lower() in PRESETS:
            c.preset = str(st["preset"]).lower()
        if str(st.get("position", "")).lower() in ("bottom", "center"):
            c.position = str(st["position"]).lower()
        if "zoom_cuts" in st:
            c.zoom_cuts = bool(st["zoom_cuts"])
        if "progress_bar" in st:
            c.progress_bar = bool(st["progress_bar"])
        if "music" in st:
            c.music = bool(st["music"])
        if "callouts_on" in st:
            c.callouts = bool(st["callouts_on"])
        if "cta_card" in st:
            c.cta_card = bool(st["cta_card"])
        if "speed" in st:
            c.speed = max(1.0, min(1.3, float(st["speed"])))
        pace = str(st.get("pace", "")).lower()
        if pace in PACES:
            c.max_gap, c.speed = PACES[pace]
        if str(st.get("hook_style", "")).lower() in ("box", "captions", "none"):
            c.hook_style = str(st["hook_style"]).lower()
        if str(st.get("callout_style", "")).lower() in ("big", "captions"):
            c.callout_style = str(st["callout_style"]).lower()
        if "broll_on" in st:
            c.broll = bool(st["broll_on"])
        if st.get("font") in FONTS:
            c.font = st["font"]
        if "highlight_color" in st:
            c.highlight_color = str(st["highlight_color"] or "")
        if "text_color" in st:
            c.text_color = str(st["text_color"] or "")
        if "caption_size" in st:
            c.caption_size = max(50, min(120, int(st["caption_size"])))
        if "emojis_on" in st:
            c.emojis = bool(st["emojis_on"])
        if "sfx" in st:
            c.sfx = bool(st["sfx"])
        if str(st.get("censor", "")).lower() in ("beep", "mute", "off"):
            c.censor = str(st["censor"]).lower()
        if "speed" in st:  # явное ускорение важнее темпа
            c.speed = max(1.0, min(1.3, float(st["speed"])))
    except (TypeError, ValueError):
        pass
    return c


def save_state(work, st):
    (work / "state.json").write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def load_state(work):
    work = Path(work)
    st = json.loads((work / "state.json").read_text(encoding="utf-8"))
    tr = json.loads((work / "transcript.json").read_text(encoding="utf-8"))
    phrases, words = build_phrases(tr)
    cl = work / "cleanup.json"
    apply_cleanup(phrases, words, json.loads(cl.read_text(encoding="utf-8")) if cl.exists() else None)
    return st, phrases, words


def render_one(work, st, phrases, words, v, cfg, say, parent=None):
    """Монтирует один вариант и добавляет его в state.json."""
    vcfg = apply_style(apply_style(cfg, load_prefs()["style"]), v.get("style"))  # запомненный стиль + правки
    info = st["info"]
    num = len(st["variants"]) + 1
    say(f"Монтирую ролик {num}: {v['name']}")
    pieces = build_pieces(v["sequence"], phrases, info["duration"], vcfg)
    if not pieces:
        raise RuntimeError("В ролике не осталось ни одной фразы.")
    total = sum(b - a for a, b in pieces)
    ass_name = f"v{num}.ass"
    broll, credits = resolve_broll(v.get("broll"), vcfg, say) if vcfg.broll else ([], [])
    fx = make_ass(pieces, words, v["hook_text"], total, vcfg, work / ass_name,
                  (v.get("style") or {}).get("fix_words"), v.get("keywords"),
                  v.get("callouts"), v.get("cta_text", ""), v.get("emojis"), broll)
    if credits:
        v = {**v, "credits": "B-roll: Pexels — " + ", ".join(dict.fromkeys(credits))}
    out = work / f"{num}_{safe_name(v['name'])}.mp4"
    render_variant(st["source"], info, pieces, ass_name, out, work, num, say, vcfg, fx)
    rec = {**v, "num": num, "parent": parent, "path": str(out), "duration": round(total / vcfg.speed, 1)}
    st["variants"].append(rec)
    save_state(work, st)
    with open(work / "captions.txt", "a", encoding="utf-8") as f:
        f.write(f"=== Ролик {num}: {rec['name']} ({rec['duration']} сек)\n"
                f"Хук на экране: {rec['hook_text']}\n{rec['caption']}\n\n")
    return rec


def process(video, workdir, cfg=None, context="", progress=None, transcript=None, plan=None):
    """Главная функция: видео -> список готовых роликов."""
    cfg = cfg or Cfg()
    say = progress or (lambda t: print(t, flush=True))
    check_ffmpeg()
    video, work = Path(video).resolve(), Path(workdir).resolve()
    work.mkdir(parents=True, exist_ok=True)

    info = probe(video)
    if transcript is None:
        say("Достаю звук...")
        audio = work / "audio.mp3"
        extract_audio(video, audio)
        say("Расшифровываю речь (Groq Whisper)...")
        transcript = transcribe(audio, cfg)
    (work / "transcript.json").write_text(json.dumps(transcript, ensure_ascii=False, indent=1), encoding="utf-8")
    st = {"source": str(video), "info": info, "context": context or cfg.context, "variants": []}
    save_state(work, st)
    if cfg.cleanup and not (work / "cleanup.json").exists():
        say("Проверяю расшифровку: ошибки, мат, неразборчивое...")
        try:
            raw_phrases, _ = build_phrases(transcript)
            cleanup = make_cleanup(raw_phrases, cfg, st["context"])
            audio = work / "audio.mp3"
            if cfg.kazakh_fix and cleanup.get("kazakh") and audio.exists() and \
                    retranscribe_kazakh(transcript, raw_phrases, cleanup["kazakh"], audio, work, cfg, say):
                (work / "transcript.json").write_text(json.dumps(transcript, ensure_ascii=False, indent=1),
                                                      encoding="utf-8")
                raw_phrases, _ = build_phrases(transcript)  # фразы поменялись — проверяем ещё раз
                cleanup = make_cleanup(raw_phrases, cfg, st["context"])
            (work / "cleanup.json").write_text(json.dumps(cleanup, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as ex:  # не критично — едем дальше без корректуры
            say(f"Корректура пропущена: {str(ex)[:120]}")
    st, phrases, words = load_state(work)
    return new_variants(work, st, phrases, words, cfg, st["context"], say, plan)


def new_variants(work, st, phrases, words, cfg, context, say, plan=None):
    if plan is None:
        say("Придумываю хуки и варианты...")
        plan = make_plan(phrases, st["info"]["duration"], cfg, context)
    (work / f"plan_{len(st['variants'])}.json").write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    return [render_one(work, st, phrases, words, v, cfg, say) for v in clean_plan(plan, phrases, cfg)]


def regenerate(workdir, instruction, cfg=None, progress=None):
    """Новые варианты из того же видео (без повторной расшифровки)."""
    cfg = cfg or Cfg()
    say = progress or (lambda t: print(t, flush=True))
    work = Path(workdir)
    st, phrases, words = load_state(work)
    context = f"{st.get('context') or ''}\nПожелание автора к новым вариантам: {instruction}".strip()
    return new_variants(work, st, phrases, words, cfg, context, say)


STYLE_HELP = """style — оформление (указывай только то, что меняешь):
  preset: "hormozi" (жирный белый, жёлтая подсветка) | "fun" (круглый шрифт, по 2 слова, зелёная) | "clean" (спокойный);
  position: "bottom" | "center" — где субтитры;
  hook_style: "box" (чёрный текст на жёлтой плашке) | "captions" (тем же стилем, что субтитры) | "none" (без хука);
  callout_style: "big" (крупный жёлтый наклонный) | "captions" (тем же стилем, что субтитры, крупнее);
  uppercase: true/false; words_per_caption: 1–5; subtitles: true/false; hook_seconds: 1–8;
  pace: "natural" | "fast" | "extra" — темп (насколько плотно режем паузы и ускоряем);
  speed: 1.0–1.3; remove_pauses: true/false; zoom_cuts: true/false; progress_bar: true/false;
  music: true/false; sfx: true/false (звуки «вжух»/«поп»); emojis_on: true/false; callouts_on: true/false;
  cta_card: true/false; censor: "beep" | "mute" | "off"; broll_on: true/false (перебивки стоковым видео);
  font: "Montserrat Black" | "Montserrat ExtraBold" | "Rubik Black" | "Rubik ExtraBold";
  text_color / highlight_color: "#RRGGBB" — цвет субтитров и подсветки слова; caption_size: 50–120;
  fix_words: {"как распозналось": "как правильно"} — исправить слово в субтитрах."""

EDIT_PROMPT = """Ты — опытный монтажёр коротких вертикальных видео и внимательный помощник автора.
Автор просит правку готового ролика простыми словами (часто голосом, с ошибками распознавания — понимай смысл).
Ролик собран из фраз исходного видео. У каждой фразы есть id и время в исходнике (мм:сс). Фразы, которые уже в ролике, помечены *.

Как работать:
1. Сначала пойми, что именно хочет автор, и перескажи это одной фразой в "understood".
2. Если автор ссылается на момент («где я говорю про цену», «на 1:20», «в конце про доставку») — найди его в расшифровке
   по смыслу и по времени. Если таких мест несколько или непонятно — не гадай: задай короткий вопрос в "questions"
   (с вариантами, например «Про цену в 0:45 или в 1:30?») и не делай изменений.
3. Изменения порядка фраз описывай операциями в "ops":
   {"op": "add", "ids": [23, 24], "after": 7}     — добавить фразы после фразы 7 ("after": "start" — в начало, "end" — в конец;
                                                      без "after" — по порядку исходника);
   {"op": "remove", "ids": [3]}                   — убрать;
   {"op": "move", "ids": [12], "after": "start"}  — переставить;
   {"op": "replace", "ids": [...]}                — задать весь порядок заново (только если просят пересобрать).
4. Тексты меняй в "set": hook_text (до 7 слов, "" — без хука), post_caption, name, keywords (слова для подсветки),
   callouts ([{"phrase_id": id, "text": "до 3 слов"}] — крупные надписи), emojis ([{"phrase_id": id, "emoji": "🔥"}]),
   cta_text (призыв в конце, "" — без призыва),
   broll ([{"phrase_id": id, "query": "english stock search", "file": "свой файл или пусто"}] — перебивки видео по теме).
5. Оформление — в "style".
6. Если автор говорит «всегда», «везде», «по умолчанию», «запомни», «в следующий раз» — поставь "remember": true:
   стиль сохранится для всех будущих роликов. Пожелания, которые не выражаются стилем
   («хуки поагрессивнее», «не убирай шутки»), положи в "notes" — они тоже запомнятся.
7. Меняй только то, о чём просят. Нельзя: резать слово посреди фразы, менять картинку, добавлять чужое видео —
   честно скажи об этом в "comment".

{style_help}
Эмодзи только из списка: {emoji_list}

Ответ — только JSON:
{"understood": "...", "questions": [], "ops": [], "set": {}, "style": {}, "remember": false, "notes": [], "comment": "..."}"""


def mmss(t):
    t = max(0, int(round(t)))
    return f"{t // 60}:{t % 60:02d}"


def transcript_text(workdir, mark=None):
    """Расшифровка с id и временем — для правок и команды /text."""
    st, phrases, _ = load_state(Path(workdir))
    mark = set(mark or [])
    return "\n".join(f"{'*' if p['id'] in mark else ' '}[{p['id']}] {mmss(p['start'])} {p['text']}" for p in phrases)


def apply_ops(seq, ops, phrases):
    by_id = {p["id"]: p for p in phrases}
    seq = list(seq)
    added = []

    def place(ids, after):
        nonlocal seq
        ids = [i for i in ids if i not in seq]
        if not ids:
            return
        if after == "start":
            pos = 0
        elif after == "end":
            pos = len(seq)
        elif isinstance(after, int) and after in seq:
            pos = seq.index(after) + 1
        else:  # по порядку исходника
            t = by_id[ids[0]]["start"]
            pos = next((k for k, x in enumerate(seq) if by_id[x]["start"] > t), len(seq))
        seq[pos:pos] = ids

    for op in ops or []:
        if not isinstance(op, dict):
            continue
        kind = str(op.get("op", "")).lower()
        ids = to_ids(op.get("ids"), set(by_id))
        after = op.get("after")
        if isinstance(after, str) and after.strip().lstrip("-").isdigit():
            after = int(after)
        if kind == "add":
            before = set(seq)
            place(ids, after)
            added += [i for i in seq if i not in before]
        elif kind == "remove":
            seq = [x for x in seq if x not in ids]
        elif kind == "move":
            seq = [x for x in seq if x not in ids]
            place(ids, after)
        elif kind == "replace" and ids:
            seq = ids
    return seq, added


def edit_variant(workdir, index, instruction, cfg=None, progress=None):
    """Правка одного ролика. Возвращает {"rec": ролик} или {"questions": [...]} если нужно уточнить."""
    cfg = cfg or Cfg()
    say = progress or (lambda t: print(t, flush=True))
    work = Path(workdir)
    st, phrases, words = load_state(work)
    cur = st["variants"][index]
    by_id = {p["id"]: p for p in phrases}
    ids = set(by_id)
    cur_lines = "\n".join(f"  [{i}] {mmss(by_id[i]['start'])} {by_id[i]['text']}" for i in cur["sequence"] if i in by_id)
    user = (f"{prefs_text()}"
            f"Расшифровка исходного видео (* — уже в ролике):\n{transcript_text(work, cur['sequence'])}\n\n"
            f"Текущий ролик «{cur['name']}» ({cur.get('duration')} сек), фразы по порядку:\n{cur_lines}\n"
            f"hook_text: {cur['hook_text']}\npost_caption: {cur['caption']}\n"
            f"keywords: {json.dumps(cur.get('keywords') or [], ensure_ascii=False)}\n"
            f"callouts: {json.dumps(cur.get('callouts') or [], ensure_ascii=False)}\n"
            f"emojis: {json.dumps(cur.get('emojis') or [], ensure_ascii=False)}\n"
            f"broll: {json.dumps(cur.get('broll') or [], ensure_ascii=False)}\n"
            f"Свои ролики автора для перебивок: {', '.join(own_broll()[:60]) or 'нет'}\n"
            f"cta_text: {cur.get('cta_text', '')}\n"
            f"style: {json.dumps(cur.get('style') or {}, ensure_ascii=False)}\n\n"
            f"Просьба автора: {instruction}")
    say("Разбираю правку...")
    system = EDIT_PROMPT.replace("{style_help}", STYLE_HELP).replace("{emoji_list}", " ".join(EMOJI_LIST))
    res = llm_json([{"role": "system", "content": system}, {"role": "user", "content": user}], cfg, effort="high")

    ops, sets = res.get("ops") or [], res.get("set") if isinstance(res.get("set"), dict) else {}
    new_style = dict(res["style"]) if isinstance(res.get("style"), dict) else {}
    questions = [str(q) for q in (res.get("questions") or []) if str(q).strip()]
    if questions and not ops and not sets and not new_style:
        return {"questions": questions, "understood": str(res.get("understood") or "")}

    seq, added = apply_ops(cur["sequence"], ops, phrases)
    if not seq:
        seq = cur["sequence"]
    style = dict(cur.get("style") or {})
    fixes = dict(style.get("fix_words") or {})
    if isinstance(new_style.get("fix_words"), dict):
        fixes.update(new_style.pop("fix_words"))
    style.update(new_style)
    if fixes:
        style["fix_words"] = fixes
        add_to_dictionary(fixes)  # запоминаем исправление для будущих видео
    remembered = False
    if res.get("remember") or res.get("notes"):
        remember(new_style if res.get("remember") else None, res.get("notes"))
        remembered = True

    v = {
        "name": str(sets.get("name") or cur["name"])[:60],
        "hook_type": cur.get("hook_type", ""),
        "hook_text": str(sets["hook_text"]).strip()[:80] if "hook_text" in sets else cur["hook_text"],
        "caption": str(sets.get("post_caption") or cur["caption"]).strip(),
        "sequence": seq,
        "style": style,
        "keywords": clean_keywords(sets["keywords"]) if "keywords" in sets else cur.get("keywords", []),
        "score": cur.get("score"),
        "why": cur.get("why", ""),
        "callouts": clean_callouts(sets["callouts"], ids) if "callouts" in sets else cur.get("callouts", []),
        "emojis": clean_emojis(sets["emojis"], ids) if "emojis" in sets else cur.get("emojis", []),
        "broll": clean_broll(sets["broll"], ids) if "broll" in sets else cur.get("broll", []),
        "cta_text": str(sets["cta_text"]).strip()[:60] if "cta_text" in sets else cur.get("cta_text", ""),
        "comment": str(res.get("comment") or "").strip()[:400],
    }
    removed = [i for i in cur["sequence"] if i not in seq]
    report = []
    if res.get("understood"):
        report.append(f"Понял так: {str(res['understood'])[:300]}")
    for i in added:
        report.append(f"+ добавил {mmss(by_id[i]['start'])} «{by_id[i]['text'][:70]}»")
    for i in removed:
        report.append(f"− убрал {mmss(by_id[i]['start'])} «{by_id[i]['text'][:70]}»")
    if remembered:
        report.append("💾 Запомнил для следующих роликов.")
    v["report"] = "\n".join(report)
    rec = render_one(work, st, phrases, words, v, cfg, say, parent=cur["num"])
    return {"rec": rec}


PREFS_PROMPT = """Автор задаёт постоянные настройки своих роликов простыми словами.
Преврати это в настройки. {style_help}
Пожелания, которые не выражаются стилем, — в notes_add (коротко, как правило для монтажёра).
Если просит забыть/убрать пожелание — в notes_remove (ключевые слова).
Текущие настройки: {current}
Ответ — только JSON: {"style": {}, "notes_add": [], "notes_remove": [], "reply": "коротко, что запомнил"}"""


def set_prefs_from_text(text, cfg=None):
    cfg = cfg or Cfg()
    p = load_prefs()
    res = llm_json([{"role": "system", "content": PREFS_PROMPT.replace("{style_help}", STYLE_HELP).replace(
        "{current}", json.dumps(p, ensure_ascii=False))},
        {"role": "user", "content": text}], cfg, effort="medium")
    style = res.get("style") if isinstance(res.get("style"), dict) else {}
    fixes = style.pop("fix_words", None)
    if isinstance(fixes, dict):
        add_to_dictionary(fixes)
    p = remember(style, res.get("notes_add"), res.get("notes_remove"))
    return str(res.get("reply") or "Запомнил."), p


# ---------------------------------------------------------------- шаблон по примеру
TEMPLATES_FILE = BASE / "templates.json"

TEMPLATE_PROMPT = """Ты — арт-директор коротких вертикальных видео. Автор прислал чужой ролик, который ему нравится,
и хочет, чтобы его ролики монтировались в таком же стиле.
Даны: кадры ролика (сетка: первая картинка — первые секунды, где хук; вторая — кадры по всему ролику),
статистика монтажа и расшифровка речи.
Опиши стиль и переведи его в наши настройки. Смотри внимательно на субтитры: где они, сколько слов в строке,
заглавные или нет, цвет текста и цвет подсветки слова, жирность и форма шрифта (геометрический/округлый),
есть ли текст-хук в начале и как он оформлен, крупные надписи, эмодзи, перебивки стоковым видео, приближения,
полоска прогресса, темп.
{style_help}
Также дай notes — 2–5 правил для монтажёра по этому примеру: какой хук (формула), структура, длина, подача.
Ответ — только JSON:
{"name": "короткое имя стиля", "summary": "2–3 предложения, что за стиль", "style": {}, "notes": []}"""


def load_templates():
    try:
        return json.loads(TEMPLATES_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_template(name, data):
    t = load_templates()
    t[name] = data
    TEMPLATES_FILE.write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")


def apply_template(name):
    t = load_templates().get(name)
    if not t:
        return None
    p = load_prefs()
    p["style"] = dict(t.get("style") or {})
    p["notes"] = [n for n in p["notes"] if not n.startswith("[шаблон]")] + \
                 [f"[шаблон] {n}" for n in t.get("notes") or []]
    p["template"] = name
    save_prefs(p)
    return t


def contact_sheet(video, out, times):
    """6 кадров в одну картинку 3x2 (для нейросети с картинками)."""
    frames = []
    for i, t in enumerate(times[:6]):
        f = out.parent / f"{out.stem}_{i}.jpg"
        run(["ffmpeg", "-y", "-ss", f"{t:.2f}", "-i", video, "-frames:v", "1",
             "-vf", "scale=360:640:force_original_aspect_ratio=decrease,pad=360:640:(ow-iw)/2:(oh-ih)/2", f])
        frames.append(f)
    while len(frames) < 6:
        frames.append(frames[-1])
    args = ["ffmpeg", "-y"]
    for f in frames:
        args += ["-i", f]
    args += ["-filter_complex", "".join(f"[{i}:v]" for i in range(6)) + "concat=n=6:v=1:a=0,tile=3x2",
             "-frames:v", "1", "-q:v", "4", out]
    run(args)
    return out


def analyze_reference(video, workdir, name="", cfg=None, progress=None):
    """Разбирает чужой ролик и сохраняет его стиль как шаблон (и делает стилем по умолчанию)."""
    import base64
    cfg = cfg or Cfg()
    say = progress or (lambda t: print(t, flush=True))
    check_ffmpeg()
    work = Path(workdir)
    work.mkdir(parents=True, exist_ok=True)
    video = Path(video)
    info = probe(video)
    dur = info["duration"]
    say("Смотрю кадры примера...")
    hook_t = [min(dur - 0.1, t) for t in (0.2, 0.8, 1.5, 2.3, 3.2, 4.5)]
    all_t = [dur * (i + 0.5) / 6 for i in range(6)]
    sheets = [contact_sheet(video, work / "sheet_hook.jpg", hook_t),
              contact_sheet(video, work / "sheet_all.jpg", all_t)]
    say("Считаю склейки и темп...")
    p = subprocess.run(["ffmpeg", "-i", str(video), "-vf", "select='gt(scene,0.3)',showinfo", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    cuts = p.stderr.count("pts_time:")
    say("Слушаю речь примера...")
    audio = work / "ref_audio.mp3"
    text = ""
    try:
        extract_audio(video, audio)
        tr = transcribe(audio, cfg)
        text = " ".join((sg.get("text") or "").strip() for sg in tr.get("segments") or [])
    except Exception as ex:
        text = f"(речь не распознана: {str(ex)[:80]})"
    wps = len(text.split()) / max(dur, 1)
    stats = (f"Длина: {dur:.0f} сек. Формат: {info['w']}x{info['h']}. Склеек: {cuts} "
             f"(в среднем кадр {dur / max(cuts + 1, 1):.1f} сек). Темп речи: {wps:.1f} слов/сек.")
    say("Разбираю стиль...")
    content = [{"type": "text", "text": f"{stats}\nРасшифровка: {text[:3000]}"}]
    for sh in sheets:
        b64 = base64.b64encode(Path(sh).read_bytes()).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    system = TEMPLATE_PROMPT.replace("{style_help}", STYLE_HELP)
    res, errors = None, []
    for json_mode in (True, False):
        body = {"model": cfg.vision_model, "temperature": 0.3,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        try:
            r = groq_call("/chat/completions", cfg, lambda: {"json": body})
            res = parse_json(r["choices"][0]["message"]["content"])
            break
        except Exception as ex:
            errors.append(str(ex)[:200])
    if res is None:
        raise RuntimeError("Не получилось разобрать пример: " + " | ".join(errors))
    style = res.get("style") if isinstance(res.get("style"), dict) else {}
    style = {k: v for k, v in style.items() if k != "fix_words"}
    name = (name or str(res.get("name") or "")).strip()[:40] or f"шаблон {len(load_templates()) + 1}"
    data = {"summary": str(res.get("summary") or "")[:500], "style": style,
            "notes": [str(n)[:200] for n in res.get("notes") or []][:6], "stats": stats}
    save_template(name, data)
    apply_template(name)
    return name, data


if __name__ == "__main__":
    load_settings()
    if len(sys.argv) < 2:
        print('Использование: python clipper.py "видео.mp4" ["ниша и CTA"]')
        sys.exit(1)
    src = Path(sys.argv[1])
    ctx = sys.argv[2] if len(sys.argv) > 2 else ""
    out_dir = BASE / "output" / f"{safe_name(src.stem)}_{time.strftime('%Y%m%d_%H%M%S')}"
    res = process(src, out_dir, Cfg(), ctx)
    print(f"\nГотово! {len(res)} роликов в папке:\n{out_dir}")
    if os.name == "nt":
        os.startfile(out_dir)
