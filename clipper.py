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
MAX_GAP = 0.45   # пауза длиннее этого (сек) вырезается
PAD_IN = 0.08    # запас перед словом
PAD_OUT = 0.15   # запас после слова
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
    run(["ffmpeg", "-y", "-i", video, "-vn", "-ac", "1", "-ar", "16000",
         "-c:a", "libmp3lame", "-b:a", "48k", out])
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


def transcribe(audio, cfg):
    data = [("model", cfg.whisper_model), ("response_format", "verbose_json"),
            ("temperature", "0"),
            ("timestamp_granularities[]", "word"),
            ("timestamp_granularities[]", "segment")]
    if cfg.language:
        data.append(("language", cfg.language))
    if cfg.whisper_prompt:
        data.append(("prompt", cfg.whisper_prompt))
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


def build_phrases(tr):
    """Слова с таймкодами -> короткие фразы (до ~7 сек) для выбора хуков."""
    segs = [s for s in (tr.get("segments") or []) if (s.get("text") or "").strip()]
    words = []
    for w in tr.get("words") or []:
        t = (w.get("word") or "").strip()
        if t:
            words.append({"w": t, "s": float(w["start"]), "e": float(w["end"])})
    if not words:  # запасной вариант: равномерно раскидываем слова сегмента
        for s in segs:
            toks = s["text"].split()
            st, en = float(s["start"]), float(s["end"])
            step = (en - st) / max(len(toks), 1)
            for i, t in enumerate(toks):
                words.append({"w": t, "s": st + i * step, "e": st + (i + 1) * step})
    words.sort(key=lambda x: x["s"])
    if not words:
        raise RuntimeError("В видео не распознана речь.")

    seg_ends = sorted(float(s["end"]) for s in segs)
    phrases, cur = [], []

    def close():
        if cur:
            phrases.append({"id": len(phrases), "start": cur[0]["s"], "end": cur[-1]["e"],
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
5. Длина обычно 25–60 секунд, вариант "short" — 15–25 секунд.
6. hook_text — текст на экране первые секунды: до 7 слов, на языке видео, без эмодзи и хэштегов. Он должен цеплять и не повторять дословно первую фразу.
7. post_caption — подпись к публикации: 1–3 коротких предложения и 3–5 хэштегов. Если автор дал CTA или кодовое слово — используй его.
8. name — 2–4 слова, чем этот вариант отличается.
9. keywords — 3–6 ключевых слов из речи (как они звучат в расшифровке): продукт, выгода, цифры. Они будут подсвечены цветом в субтитрах.
10. score — оценка вирусного потенциала от 1 до 10, why — одна короткая фраза, почему такая оценка.

Ответ — только JSON без пояснений:
{{"variants":[{{"name":"...","hook_type":"quote","hook_text":"...","hook_segments":[12],"body_segments":[0,1,2,5],"post_caption":"...","keywords":["..."],"score":8,"why":"..."}}]}}"""


def parse_json(text):
    text = (text or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise ValueError("нет JSON в ответе")
    return json.loads(m.group(0))


def make_plan(phrases, duration, cfg, context):
    lines = "\n".join(f"[{p['id']}] {p['start']:.1f}–{p['end']:.1f}с: {p['text']}" for p in phrases)
    user = (f"Контекст от автора (ниша, CTA, пожелания): {context or 'нет'}\n"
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
        ws = p["words"]
        if cfg.remove_pauses and ws:
            groups = [[ws[0]]]
            for w in ws[1:]:
                if w["s"] - groups[-1][-1]["e"] > MAX_GAP:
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


def ass_time(t):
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


def make_ass(pieces, words, hook_text, total, cfg, path, fixes=None, keywords=None):
    look = look_for(cfg)
    fixes = {str(k).lower().strip(): str(v) for k, v in (fixes or {}).items() if str(k).strip()}
    key_stems = {_stem(k) for kw in (keywords or []) for k in str(kw).split() if len(k) > 2}

    # слова исходника -> время в новом ролике
    out_words, t0 = [], 0.0
    for a, b in pieces:
        for w in words:
            mid = (w["s"] + w["e"]) / 2
            if a <= mid <= b:
                s = t0 + max(0.0, w["s"] - a)
                e = t0 + min(b, w["e"]) - a
                txt = w["w"].strip(" ,.;:—-«»\"")
                txt = fixes.get(txt.lower(), txt)
                if txt:
                    low = txt.lower()
                    is_key = bool(re.search(r"\d", txt)) or low in MONEY_WORDS or _stem(txt) in key_stems
                    out_words.append({"w": txt.upper() if look["upper"] else txt, "s": s,
                                      "e": max(e, s + 0.05), "key": is_key,
                                      "end": bool(re.search(r"[.!?…]$", w["w"].strip()))})
        t0 += b - a

    chunks, cur = [], []
    max_chars = 15 if look["size"] >= 80 else 20
    for w in out_words:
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
        hook_end = min(cfg.hook_seconds, total)
        events.append(f"Dialogue: 1,{ass_time(0)},{ass_time(hook_end)},Hook,,0,0,0,,"
                      "{\\fad(120,200)\\fscx85\\fscy85\\t(0,140,\\fscx100\\fscy100)}"
                      + wrap(hook_text.upper() if look["upper"] else hook_text))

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

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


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


def render_variant(src, info, pieces, ass_name, out_path, work, idx, progress, cfg):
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
    total = sum(b - a for a, b in pieces)

    inputs = ["-f", "concat", "-safe", "0", "-i", f"v{idx}_list.txt"]
    fc = f"[0:v]subtitles={ass_name}:fontsdir=fonts"
    if cfg.progress_bar:
        fc += (f"[s];color=c=0xFFD700:s={W}x14:r=30[bar];"
               f"[s][bar]overlay=x='-w+w*t/{total:.3f}':y=H-h:shortest=1")
    fc += "[v];[0:a]loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000"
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
    make_ass(pieces, words, v["hook_text"], total, vcfg, work / ass_name,
             (v.get("style") or {}).get("fix_words"), v.get("keywords"))
    out = work / f"{num}_{safe_name(v['name'])}.mp4"
    render_variant(st["source"], info, pieces, ass_name, out, work, num, say, vcfg)
    rec = {**v, "num": num, "parent": parent, "path": str(out), "duration": round(total, 1)}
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
- style — стиль: subtitles (true/false — субтитры вкл/выкл), uppercase (true/false — заглавные),
  words_per_caption (1–5 слов в строке), hook_seconds (1–8 — сколько секунд висит хук),
  remove_pauses (true/false — вырезать паузы),
  preset ("hormozi" — жирный белый с жёлтой подсветкой, "fun" — круглый шрифт, по 2 слова, зелёная подсветка,
  "clean" — спокойный, обычные буквы), position ("bottom" — внизу, "center" — по центру),
  zoom_cuts (true/false — приближение на склейках), progress_bar (true/false — полоска прогресса внизу),
  music (true/false — фоновая музыка из папки music),
  fix_words — исправления слов в субтитрах: {"как распозналось": "как правильно"} (по одному слову).

Меняй только то, о чём просят; всё остальное оставь как было.
Если просьбу выполнить нельзя (музыка, эффекты, перекрасить видео, обрезать часть фразы) — сделай что можешь и честно напиши об этом в comment.

Ответ — только JSON:
{"name":"...","hook_text":"...","sequence":[...],"post_caption":"...","keywords":[...],"style":{...},"comment":"коротко, что изменил"}"""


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
