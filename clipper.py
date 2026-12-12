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
Фразы с пометкой [неразборчиво] лучше не использовать.

Ответ — только JSON без пояснений:
{{"variants":[{{"name":"...","hook_type":"quote","hook_text":"...","hook_segments":[12],"body_segments":[0,1,2,5],"post_caption":"...","keywords":["..."],"score":8,"why":"...","callouts":[{{"phrase_id":5,"text":"..."}}],"cta_text":"..."}}]}}"""


def parse_json(text):
    text = (text or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("нет JSON в ответе")
    return json.loads(m.group(0))


def make_plan(phrases, duration, cfg, context):
    lines = "\n".join(f"[{p['id']}] {p['start']:.1f}–{p['end']:.1f}с: {p['text']}" for p in phrases)
    user = (f"Контекст от автора (ниша, CTA, пожелания): {context or 'нет'}\n"
            f"{profiles_text()}"
            f"Длительность исходника: {duration:.0f} сек\n"
            f"Нужно роликов: {cfg.variants}\n\nРасшифровка:\n{lines}")
    messages = [{"role": "system", "content": SYSTEM_PROMPT.format(n=cfg.variants)},
                {"role": "user", "content": user}]
    return llm_json(messages, cfg)


def llm_json(messages, cfg):
    errors = []
    for model in [m for m in (cfg.llm_model, cfg.llm_fallback) if m]:
        for json_mode in (True, False):
            body = {"model": model, "messages": messages, "temperature": 0.6}
            if json_mode:
                body["response_format"] = {"type": "json_object"}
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
                if w["s"] - groups[-1][-1]["e"] > MAX_GAP or skipped:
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
    return look


def _stem(w):
    w = w.lower().strip(" ,.;:!?—-«»\"'")
    return w[:max(4, len(w) - 2)] if len(w) > 4 else w


def make_ass(pieces, words, hook_text, total, cfg, path, fixes=None, keywords=None,
             callouts=None, cta_text=""):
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

    if hook_text:
        hook_end = min(cfg.hook_seconds * sp, total)
        events.append(f"Dialogue: 1,{ass_time(0)},{ass_time(hook_end)},Hook,,0,0,0,,"
                      "{\\fad(120,200)\\fscx85\\fscy85\\t(0,140,\\fscx100\\fscy100)}"
                      + wrap(hook_text.upper() if look["upper"] else hook_text))

    # инфографика: крупная надпись, пока звучит фраза
    if cfg.callouts:
        for c in callouts or []:
            ws = [x for x in out_words if x["pid"] == c["phrase_id"]]
            if not ws:
                continue
            cs = max(ws[0]["s"], cfg.hook_seconds * sp if hook_text else 0)
            ce = min(ws[-1]["e"] + 0.3, cs + 2.5)
            if cfg.cta_card and cta_text and total > 6:
                ce = min(ce, max(total - 3.0 * sp, total * 0.7) - 0.1)  # не налезаем на призыв
            if ce - cs < 0.6:
                continue
            txt = wrap(c["text"].upper(), 12)
            events.append(f"Dialogue: 2,{ass_time(cs)},{ass_time(ce)},Callout,,0,0,0,,"
                          "{\\fad(60,150)\\frz-4\\fscx30\\fscy30\\t(0,140,\\fscx118\\fscy118)"
                          "\\t(140,240,\\fscx100\\fscy100)}" + txt)
    # призыв в конце
    if cfg.cta_card and cta_text and total > 6:
        cs = max(total - 3.0 * sp, total * 0.7)
        events.append(f"Dialogue: 3,{ass_time(cs)},{ass_time(total)},CTA,,0,0,0,,"
                      "{\\fad(150,0)\\fscx60\\fscy60\\t(0,160,\\fscx105\\fscy105)\\t(160,260,\\fscx100\\fscy100)}"
                      + wrap(cta_text.upper(), 18) + "\\N↓")

    align, margin = (5, 0) if cfg.position == "center" else (2, 560)
    f, color = look["font"], look["color"].replace("&H", "&H00")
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
Style: Callout,{f},116,&H0000D7FF,&H0000D7FF,&H00000000,&HA0000000,0,0,0,0,100,100,0,0,1,10,6,8,80,80,470,1
Style: CTA,Montserrat Black,76,&H00FFFFFF,&H00FFFFFF,&H0046B400,&H0046B400,0,0,0,0,100,100,0,0,3,22,0,5,100,100,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return [[a / sp, b / sp] for a, b in bleeps]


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


def pick_music(idx):
    folder = BASE / "music"
    files = sorted(p for p in folder.glob("*") if p.suffix.lower() in (".mp3", ".m4a", ".wav", ".aac", ".ogg")) \
        if folder.exists() else []
    return files[(idx - 1) % len(files)] if files else None


def render_variant(src, info, pieces, ass_name, out_path, work, idx, progress, cfg, bleeps=None):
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

    inputs = ["-f", "concat", "-safe", "0", "-i", f"v{idx}_list.txt"]
    speed_v = f"setpts=PTS/{sp:.3f},fps=30," if sp > 1.001 else ""
    fc = f"[0:v]{speed_v}subtitles={ass_name}:fontsdir=fonts"
    if cfg.progress_bar:
        fc += (f"[s];color=c=0xFFD700:s={W}x14:r=30[bar];"
               f"[s][bar]overlay=x='-w+w*t/{total:.3f}':y=H-h:shortest=1")
    fc += "[v];[0:a]" + (f"atempo={sp:.3f}," if sp > 1.001 else "") + "aresample=48000"
    beep = None
    if bleeps and cfg.censor in ("beep", "mute"):
        # глушим до loudnorm: после него время кадров звука сбивается
        cond = "+".join(f"between(t,{a - 0.03:.3f},{b + 0.03:.3f})" for a, b in bleeps)
        fc += f",volume=0:enable='{cond}'"
        if cfg.censor == "beep":
            beep = cond
    fc += ",loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000,aformat=channel_layouts=stereo"
    if beep:
        fc += ("[vo];sine=frequency=1000:sample_rate=48000,aformat=channel_layouts=stereo,volume=1.6,"
               f"volume=0:enable='not({beep})'[bp];[vo][bp]amix=inputs=2:duration=first:normalize=0")
    music = pick_music(idx) if cfg.music else None
    if music:
        inputs += ["-stream_loop", "-1", "-i", str(music)]
        fc += (f",asplit=2[voice][sc];[1:a]aresample=48000,aformat=channel_layouts=stereo,"
               f"volume={cfg.music_volume:.3f}[m];"
               "[m][sc]sidechaincompress=threshold=0.02:ratio=10:attack=15:release=350[md];"
               "[voice][md]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.95[a]")
    else:
        fc += "[a]"
    run(["ffmpeg", "-y", *inputs, "-filter_complex", fc, "-map", "[v]", "-map", "[a]",
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
         "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-t", f"{total:.3f}",
         "-movflags", "+faststart", out_path.name], cwd=work)
    for i in range(len(pieces)):
        (work / f"v{idx}_p{i:03d}.mkv").unlink(missing_ok=True)


def safe_name(s):
    s = re.sub(r"[^\w\- ]+", "", s, flags=re.U).strip().replace(" ", "_")
    return s[:40] or "variant"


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
        if str(st.get("censor", "")).lower() in ("beep", "mute", "off"):
            c.censor = str(st["censor"]).lower()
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
    vcfg = apply_style(cfg, v.get("style"))
    info = st["info"]
    num = len(st["variants"]) + 1
    say(f"Монтирую ролик {num}: {v['name']}")
    pieces = build_pieces(v["sequence"], phrases, info["duration"], vcfg)
    if not pieces:
        raise RuntimeError("В ролике не осталось ни одной фразы.")
    total = sum(b - a for a, b in pieces)
    ass_name = f"v{num}.ass"
    bleeps = make_ass(pieces, words, v["hook_text"], total, vcfg, work / ass_name,
                      (v.get("style") or {}).get("fix_words"), v.get("keywords"),
                      v.get("callouts"), v.get("cta_text", ""))
    out = work / f"{num}_{safe_name(v['name'])}.mp4"
    render_variant(st["source"], info, pieces, ass_name, out, work, num, say, vcfg, bleeps)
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


EDIT_PROMPT = """Ты — монтажёр коротких вертикальных видео. Есть готовый ролик, собранный из фраз расшифровки (по id).
Автор просит правку. Верни новую версию ролика целиком.

Что можно менять:
- sequence — итоговый порядок фраз (только id из расшифровки, любой порядок): убирать, добавлять, переставлять фразы;
- hook_text — текст на экране в начале (до 7 слов; пустая строка — без текста);
- post_caption — подпись к публикации;
- name — 2–4 слова о варианте;
- keywords — слова, которые подсвечиваются цветом в субтитрах;
- callouts — крупные надписи поверх видео: [{"phrase_id": id, "text": "до 3 слов"}] (фраза должна быть в sequence);
- cta_text — призыв на экране в конце (до 6 слов, пусто — без призыва);
- style — стиль: subtitles (true/false — субтитры вкл/выкл), uppercase (true/false — заглавные),
  words_per_caption (1–5 слов в строке), hook_seconds (1–8 — сколько секунд висит хук),
  remove_pauses (true/false — вырезать паузы),
  preset ("hormozi" — жирный белый с жёлтой подсветкой, "fun" — круглый шрифт, по 2 слова, зелёная подсветка,
  "clean" — спокойный, обычные буквы), position ("bottom" — внизу, "center" — по центру),
  zoom_cuts (true/false — приближение на склейках), progress_bar (true/false — полоска прогресса внизу),
  music (true/false — фоновая музыка из папки music),
  callouts_on (true/false — крупные надписи-инфографика), cta_card (true/false — призыв в конце),
  censor ("beep" — запикать мат, "mute" — заглушить, "off" — оставить),
  speed (1.0–1.3 — ускорение ролика, 1.0 — без ускорения),
  fix_words — исправления слов в субтитрах: {"как распозналось": "как правильно"} (по одному слову).

Меняй только то, о чём просят; всё остальное оставь как было.
Если просьбу выполнить нельзя (музыка, эффекты, перекрасить видео, обрезать часть фразы) — сделай что можешь и честно напиши об этом в comment.

Ответ — только JSON:
{"name":"...","hook_text":"...","sequence":[...],"post_caption":"...","keywords":[...],"callouts":[...],"cta_text":"...","style":{...},"comment":"коротко, что изменил"}"""


def edit_variant(workdir, index, instruction, cfg=None, progress=None):
    """Правка одного ролика по просьбе. index — номер в state.json (с нуля)."""
    cfg = cfg or Cfg()
    say = progress or (lambda t: print(t, flush=True))
    work = Path(workdir)
    st, phrases, words = load_state(work)
    cur = st["variants"][index]
    by_id = {p["id"]: p for p in phrases}
    lines = "\n".join(f"[{p['id']}] {p['start']:.1f}–{p['end']:.1f}с: {p['text']}" for p in phrases)
    cur_lines = "\n".join(f"  [{i}] {by_id[i]['text']}" for i in cur["sequence"] if i in by_id)
    user = (f"Расшифровка всего видео:\n{lines}\n\n"
            f"Текущий ролик «{cur['name']}» ({cur.get('duration')} сек):\n"
            f"hook_text: {cur['hook_text']}\n"
            f"sequence (по порядку):\n{cur_lines}\n"
            f"post_caption: {cur['caption']}\n"
            f"keywords: {json.dumps(cur.get('keywords') or [], ensure_ascii=False)}\n"
            f"callouts: {json.dumps(cur.get('callouts') or [], ensure_ascii=False)}\n"
            f"cta_text: {cur.get('cta_text', '')}\n"
            f"style: {json.dumps(cur.get('style') or {}, ensure_ascii=False)}\n\n"
            f"Просьба автора: {instruction}")
    say("Разбираю правку...")
    res = llm_json([{"role": "system", "content": EDIT_PROMPT}, {"role": "user", "content": user}], cfg)

    ids = {p["id"] for p in phrases}
    seq = to_ids(res.get("sequence"), ids) or cur["sequence"]
    style = dict(cur.get("style") or {})
    if isinstance(res.get("style"), dict):
        new_style = dict(res["style"])
        fixes = dict(style.get("fix_words") or {})
        if isinstance(new_style.get("fix_words"), dict):
            fixes.update(new_style.pop("fix_words"))
        style.update(new_style)
        if fixes:
            style["fix_words"] = fixes
            add_to_dictionary(fixes)  # запоминаем исправление для будущих видео
    v = {
        "name": str(res.get("name") or cur["name"])[:60],
        "hook_type": cur.get("hook_type", ""),
        "hook_text": str(res["hook_text"]).strip()[:80] if "hook_text" in res else cur["hook_text"],
        "caption": str(res.get("post_caption") or cur["caption"]).strip(),
        "sequence": seq,
        "style": style,
        "keywords": clean_keywords(res["keywords"]) if "keywords" in res else cur.get("keywords", []),
        "score": cur.get("score"),
        "why": cur.get("why", ""),
        "callouts": clean_callouts(res["callouts"], ids) if "callouts" in res else cur.get("callouts", []),
        "cta_text": str(res["cta_text"]).strip()[:60] if "cta_text" in res else cur.get("cta_text", ""),
        "comment": str(res.get("comment") or "").strip()[:400],
    }
    return render_one(work, st, phrases, words, v, cfg, say, parent=cur["num"])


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
