"""
bot.py — Telegram-бот: присылаешь видео с телефона, получаешь обратно несколько коротких вариантов.
Правки: ответь (reply) на любой ролик текстом или голосом — бот пересоберёт его.
Новые варианты: ответь на своё исходное видео — бот сделает ещё варианты без повторной расшифровки.

Работает через Telethon (протокол MTProto), поэтому принимает видео до 2 ГБ.
"""
import asyncio
import json
import os
import re
import shutil
import time
import traceback
from pathlib import Path

from telethon import TelegramClient, events

import clipper
import updater

BASE = Path(__file__).resolve().parent
clipper.load_settings(BASE / "settings.env")

API_ID = clipper.env("TELEGRAM_API_ID")
API_HASH = clipper.env("TELEGRAM_API_HASH")
BOT_TOKEN = clipper.env("TELEGRAM_BOT_TOKEN")
ALLOWED = {int(x) for x in re.split(r"[,\s;]+", clipper.env("ALLOWED_USER_IDS")) if x.strip().isdigit()}
KEEP_DAYS = float(clipper.env("KEEP_DAYS", "3") or 3)
JOBS = BASE / "jobs"
MAP_FILE = JOBS / "messages.json"

missing = [n for n, v in (("TELEGRAM_API_ID", API_ID), ("TELEGRAM_API_HASH", API_HASH),
                          ("TELEGRAM_BOT_TOKEN", BOT_TOKEN), ("GROQ_API_KEY", clipper.env("GROQ_API_KEY")))
           if not v]
if missing:
    raise SystemExit("Заполни в settings.env: " + ", ".join(missing))

HELP = """Привет! Пришли мне видео (лучше файлом, без сжатия) — сделаю из него несколько коротких роликов:
• разные хуки в начале
• субтитры с подсветкой слов
• без пауз, звук выровнен, формат 9:16

В подписи к видео можно написать нишу и призыв:
«ниша: микрозелень, CTA: напиши ЗЕЛЕНЬ в директ»

✏️ ПРАВКИ: ответь (свайп влево → Ответить) на любой ролик текстом или голосовым, например:
• «поменяй хук на: Зелень зимой? Легко»
• «убери первую фразу и сделай короче, до 20 секунд»
• «в конец добавь фразу про скидку»
• «субтитры по 2 слова, не заглавными»
• «в субтитрах исправь Астона на Астана»
• «стиль fun» / «стиль clean» / «субтитры по центру»
• «добавь полоску прогресса» / «без приближений» / «без музыки»
• «добавь надпись 200 СЕМЕЙ, когда говорю про семьи» / «убери призыв в конце»
• «не запикивай мат» / «мат просто заглушить»
• «добавь момент, где я говорю про доставку» / «добавь 1:20–1:35 после первой фразы»
• «хук и надписи сделай как субтитры» / «темп быстрее» / «добавь эмодзи» / «без звуков»
Если бот не уверен, он переспросит — просто ответь на его вопрос.

💾 ЗАПОМНИТЬ НАВСЕГДА: в правке скажи «всегда…» или напиши боту отдельно:
«всегда хук тем же стилем, что субтитры», «запомни: ролики не длиннее 30 секунд».
/style — что запомнено, /style сброс — забыть.
📝 /text — ответь этой командой на ролик, пришлю расшифровку с временем.

🎨 ШАБЛОН ПО ПРИМЕРУ: пришли чужой ролик, который нравится, с подписью «шаблон» (можно с именем:
«шаблон Хормози»). Разберу стиль субтитров, хуков и темпа — и следующие ролики сделаю так же.
/templates — список шаблонов.

🎬 ПЕРЕБИВКИ (B-roll): бот сам вставляет видео по теме с Pexels (нужен бесплатный ключ PEXELS_API_KEY)
и твои ролики из папки broll. Правки: «добавь перебивку с микрозеленью на фразу про урожай», «без перебивок».
Каждая правка — новый ролик, старый остаётся.

🔁 ЕЩЁ ВАРИАНТЫ: ответь на своё исходное видео, например «сделай ещё 3 варианта, посмешнее».

Видео и правки хранятся {days} дн.
Команды: /id — твой Telegram id, /version — версия, /update — обновить бота,
/dict — словарь исправлений (например: /dict Астона = Астана)."""

client = TelegramClient(str(BASE / "bot_session"), int(API_ID), API_HASH)
lock = asyncio.Lock()


# ------------------------------------------------ связь «сообщение -> ролик»
def map_load():
    try:
        return json.loads(MAP_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def map_set(chat_id, msg_id, job, index, pending=""):
    m = map_load()
    m[f"{chat_id}:{msg_id}"] = [str(job), index, pending]
    JOBS.mkdir(exist_ok=True)
    MAP_FILE.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")


def map_get(chat_id, msg_id):
    ref = map_load().get(f"{chat_id}:{msg_id}")
    if ref and Path(ref[0], "state.json").exists():
        return Path(ref[0]), ref[1], (ref[2] if len(ref) > 2 else "")
    return None


def cleanup():
    """Удаляет задания старше KEEP_DAYS дней."""
    if not JOBS.exists():
        return
    limit = time.time() - KEEP_DAYS * 86400
    for d in JOBS.iterdir():
        if d.is_dir():
            marker = d / "state.json"
            mtime = (marker if marker.exists() else d).stat().st_mtime
            if mtime < limit:
                shutil.rmtree(d, ignore_errors=True)
    m = {k: v for k, v in map_load().items() if Path(v[0]).exists()}
    MAP_FILE.write_text(json.dumps(m, ensure_ascii=False), encoding="utf-8")


# ------------------------------------------------ вспомогательное
def allowed(uid):
    return not ALLOWED or uid in ALLOWED


def is_video(msg):
    if msg.video:
        return True
    d = msg.document
    return bool(d and (d.mime_type or "").startswith("video/"))


class Status:
    """Одно сообщение-статус, которое бот редактирует по ходу работы."""

    def __init__(self, msg):
        self.msg, self.t, self.text = msg, 0.0, ""
        self.loop = asyncio.get_running_loop()

    async def set(self, text, force=False):
        now = time.time()
        if text == self.text or (not force and now - self.t < 3):
            return
        self.t, self.text = now, text
        try:
            await self.msg.edit(text)
        except Exception:
            pass

    def from_thread(self, text):  # вызывается из потока монтажа
        print(text, flush=True)
        asyncio.run_coroutine_threadsafe(self.set(text, force=True), self.loop)


async def send_clip(e, job, rec, extra=""):
    cap = f"Ролик {rec['num']}: {rec['name']} ({rec['duration']} сек)\n"
    if rec.get("score"):
        cap += f"Оценка: {rec['score']}/10" + (f" — {rec['why']}" if rec.get("why") else "") + "\n"
    if extra:
        cap += extra + "\n"
    if rec.get("report"):
        cap += rec["report"] + "\n"
    if rec.get("credits"):
        cap += rec["credits"] + "\n"
    cap += f"Хук: {rec['hook_text'] or '—'}\n\n{rec['caption']}"
    msg = await client.send_file(e.chat_id, rec["path"], caption=cap[:1000],
                                 supports_streaming=True, reply_to=e.id)
    map_set(e.chat_id, msg.id, job, rec["num"] - 1)


# ------------------------------------------------ команды
@client.on(events.NewMessage(incoming=True, pattern=r"^/(start|help)"))
async def on_start(e):
    await e.reply(HELP.format(days=int(KEEP_DAYS)) + f"\n\nТвой id: {e.sender_id}")


@client.on(events.NewMessage(incoming=True, pattern=r"^/id"))
async def on_id(e):
    await e.reply(f"Твой id: {e.sender_id}")


RESTART_NOTE = JOBS / "restart_note.json"
TEMPLATE_WORDS = re.compile(r"^(шаблон|пример|референс|стиль как)", re.I)


async def on_template_video(e, name):
    st = Status(await e.reply("Пример получен. Разберу его стиль..."))
    async with lock:
        job = JOBS / f"tpl_{time.strftime('%Y%m%d_%H%M%S')}_{e.id}"
        job.mkdir(parents=True, exist_ok=True)
        try:
            src = await e.message.download_media(file=str(job))
            tname, data = await asyncio.to_thread(clipper.analyze_reference, src, job, name,
                                                  clipper.Cfg(), st.from_thread)
            lines = [f"• {k}: {v}" for k, v in data["style"].items()] + [f"• {n}" for n in data["notes"]]
            await e.reply(f"🎨 Шаблон «{tname}» сохранён и включён для следующих роликов.\n\n"
                          f"{data['summary']}\n\n" + "\n".join(lines) +
                          "\n\nВсе шаблоны: /templates. Вернуть обычный стиль: /style сброс")
            await st.set("✅ Готово.", force=True)
        except Exception as ex:
            traceback.print_exc()
            await e.reply("❌ Ошибка:\n" + str(ex)[-900:])
        finally:
            shutil.rmtree(job, ignore_errors=True)


@client.on(events.NewMessage(incoming=True, pattern=r"^/templates"))
async def on_templates(e):
    """/templates — список; /templates имя — включить шаблон."""
    if not allowed(e.sender_id):
        return
    arg = (e.raw_text or "")[10:].strip()
    t = clipper.load_templates()
    if arg:
        name = next((k for k in t if k.lower() == arg.lower()), None) or \
               next((k for k in t if arg.lower() in k.lower()), None)
        if name and clipper.apply_template(name):
            await e.reply(f"🎨 Включил шаблон «{name}».")
        else:
            await e.reply("Не нашёл такой шаблон. Список: /templates")
        return
    cur = clipper.load_prefs().get("template", "")
    if not t:
        await e.reply("Шаблонов пока нет. Пришли чужой ролик с подписью «шаблон» — разберу его стиль.")
        return
    await e.reply("Шаблоны:\n" + "\n".join(f"{'✅' if k == cur else '•'} {k} — {v.get('summary', '')[:80]}"
                                              for k, v in t.items()) + "\n\nВключить: /templates имя")
PREF_WORDS = re.compile(r"^(всегда|везде|запомни|по умолчанию|в следующий раз|больше не|никогда|теперь всегда)", re.I)


@client.on(events.NewMessage(incoming=True, pattern=r"^/text"))
async def on_text_cmd(e):
    """Ответь /text на ролик или исходное видео — пришлю расшифровку с временем."""
    if not allowed(e.sender_id):
        return
    ref = map_get(e.chat_id, e.reply_to_msg_id) if e.is_reply else None
    if not ref:
        await e.reply("Ответь командой /text на ролик или на своё исходное видео.")
        return
    job, index, _ = ref
    st_, _, _ = clipper.load_state(job)
    mark = st_["variants"][index]["sequence"] if index >= 0 else []
    text = clipper.transcript_text(job, mark)
    path = Path(job) / "расшифровка.txt"
    path.write_text("* — фраза есть в этом ролике. Можно писать: «добавь момент 1:20», «убери фразу 14».\n\n"
                    + text, encoding="utf-8")
    await client.send_file(e.chat_id, str(path), reply_to=e.id, caption="Расшифровка с временем")


@client.on(events.NewMessage(incoming=True, pattern=r"^/style"))
async def on_style(e):
    """/style — что я запомнил; /style сброс — забыть; /style <пожелание> — запомнить."""
    if not allowed(e.sender_id):
        return
    arg = (e.raw_text or "")[6:].strip()
    if arg.lower() in ("сброс", "reset", "забудь"):
        clipper.save_prefs({"style": {}, "notes": []})
        await e.reply("Забыл все запомненные настройки.")
        return
    if arg:
        reply, p = await asyncio.to_thread(clipper.set_prefs_from_text, arg)
        await e.reply("💾 " + reply)
        return
    p = clipper.load_prefs()
    lines = [f"• {k}: {v}" for k, v in p["style"].items()] + [f"• {n}" for n in p["notes"]]
    await e.reply("Что я запомнил:\n" + ("\n".join(lines) or "пока ничего") +
                  "\n\nНапиши, например: «всегда хук тем же стилем, что субтитры» или /style сброс")


@client.on(events.NewMessage(incoming=True, pattern=r"^/dict"))
async def on_dict(e):
    """/dict — показать словарь; /dict Астона = Астана — добавить исправление."""
    if not allowed(e.sender_id):
        return
    arg = (e.raw_text or "")[5:].strip()
    if "=" in arg:
        a, b = arg.split("=", 1)
        clipper.add_to_dictionary({a.strip(): b.strip()})
        await e.reply(f"Запомнил: «{a.strip()}» → «{b.strip()}». Будет исправляться во всех новых видео.")
        return
    d = clipper.load_dictionary()
    text = "\n".join(f"{k} → {v}" for k, v in d.items()) or "пока пусто"
    await e.reply("Словарь исправлений:\n" + text + "\n\nДобавить: /dict как распозналось = как правильно")


@client.on(events.NewMessage(incoming=True, pattern=r"^/version"))
async def on_version(e):
    v = updater.local_version()
    await e.reply(f"Версия: {v or 'неизвестна'}")


@client.on(events.NewMessage(incoming=True, pattern=r"^/update"))
async def on_update(e):
    if not allowed(e.sender_id):
        return
    if lock.locked():
        await e.reply("Сейчас идёт монтаж. Попробуй обновить, когда он закончится.")
        return
    async with lock:
        msg = await e.reply("Проверяю обновления...")
        try:
            ok, text = await asyncio.to_thread(updater.update, "force" in (e.raw_text or ""))
        except Exception as ex:
            await msg.edit(f"❌ Не получилось обновиться:\n{ex}")
            return
        await msg.edit(text + ("\n\nПерезапускаюсь..." if ok else ""))
        if ok:
            JOBS.mkdir(exist_ok=True)
            RESTART_NOTE.write_text(json.dumps({"chat": e.chat_id}), encoding="utf-8")
            await client.disconnect()
            os._exit(3)  # start_bot.bat увидит код 3 и запустит бота заново


async def send_restart_note():
    if RESTART_NOTE.exists():
        try:
            chat = json.loads(RESTART_NOTE.read_text(encoding="utf-8"))["chat"]
            v = updater.local_version()
            await client.send_message(chat, f"✅ Бот перезапущен, версия {v}.")
        except Exception:
            pass
        RESTART_NOTE.unlink(missing_ok=True)


# ------------------------------------------------ новое видео
@client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private and is_video(e.message)))
async def on_video(e):
    if not allowed(e.sender_id):
        await e.reply(f"Нет доступа. Твой id: {e.sender_id}")
        return
    context = (e.message.message or "").strip()
    m_tpl = TEMPLATE_WORDS.match(context)
    if m_tpl:  # чужой ролик как пример стиля
        await on_template_video(e, context[m_tpl.end():].strip(" :—-"))
        return
    st = Status(await e.reply("Видео получено. " + ("Жду, пока закончится предыдущее..." if lock.locked() else "Скачиваю...")))

    async with lock:
        job = JOBS / f"{time.strftime('%Y%m%d_%H%M%S')}_{e.id}"
        job.mkdir(parents=True, exist_ok=True)

        async def dl_progress(cur, total):
            await st.set(f"Скачиваю видео: {cur * 100 // max(total, 1)}%")

        try:
            src = await e.message.download_media(file=str(job), progress_callback=dl_progress)
            results = await asyncio.to_thread(clipper.process, src, job, clipper.Cfg(), context, st.from_thread)
            map_set(e.chat_id, e.id, job, -1)  # исходное видео — для «ещё вариантов»
            await st.set(f"Готово: {len(results)} роликов. Отправляю...", force=True)
            for rec in results:
                await send_clip(e, job, rec)
            await st.set(f"✅ Готово: {len(results)} роликов.\n"
                         "Чтобы поправить ролик — ответь на него текстом или голосом.", force=True)
        except Exception as ex:
            traceback.print_exc()
            await e.reply("❌ Ошибка:\n" + str(ex)[-900:])
            if not (job / "state.json").exists():
                shutil.rmtree(job, ignore_errors=True)
        finally:
            cleanup()


# ------------------------------------------------ правки (ответ на ролик)
@client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private and e.is_reply and not is_video(e.message)
                             and not (e.raw_text or "").startswith("/")))
async def on_reply(e):
    if not allowed(e.sender_id):
        return
    ref = map_get(e.chat_id, e.reply_to_msg_id)
    if not ref:
        await e.reply("Не нашёл этот ролик. Ответь именно на ролик от бота "
                      f"(или на своё исходное видео). Ролики хранятся {int(KEEP_DAYS)} дн.")
        return
    job, index, pending = ref
    m = e.message
    if not (m.raw_text or m.voice or m.audio):
        await e.reply("Напиши или надиктуй голосом, что поправить.")
        return
    st = Status(await e.reply("Принял. " + ("Жду очереди..." if lock.locked() else "Работаю...")))

    async with lock:
        try:
            instruction = (m.raw_text or "").strip()
            if m.voice or m.audio:
                await st.set("Слушаю голосовое...", force=True)
                vpath = await m.download_media(file=str(job / f"voice_{e.id}.ogg"))
                instruction = await asyncio.to_thread(clipper.transcribe_text, vpath, clipper.Cfg())
                if not instruction:
                    await st.set("Не расслышал. Повтори текстом, пожалуйста.", force=True)
                    return
                await e.reply(f"Понял так: «{instruction}»")

            if pending:  # это ответ на уточняющий вопрос бота
                instruction = f"{pending}\nУточнение автора: {instruction}"
            if index < 0:  # ответ на исходное видео — новые варианты
                results = await asyncio.to_thread(clipper.regenerate, job, instruction,
                                                  clipper.Cfg(), st.from_thread)
                for rec in results:
                    await send_clip(e, job, rec)
                await st.set(f"✅ Ещё {len(results)} вариантов готово.", force=True)
            else:
                res = await asyncio.to_thread(clipper.edit_variant, job, index, instruction,
                                              clipper.Cfg(), st.from_thread)
                if "questions" in res:  # бот не уверен — спрашивает, а не гадает
                    text = "❓ Уточни, пожалуйста:\n" + "\n".join(f"• {q}" for q in res["questions"])
                    if res.get("understood"):
                        text = f"Понял так: {res['understood']}\n\n" + text
                    q = await e.reply(text + "\n\nОтветь на это сообщение.")
                    map_set(e.chat_id, q.id, job, index, instruction)
                    await st.set("Жду уточнения.", force=True)
                    return
                rec = res["rec"]
                extra = f"Правка ролика {rec['parent']}"
                if rec.get("comment"):
                    extra += f": {rec['comment']}"
                await send_clip(e, job, rec, extra)
                await st.set("✅ Правка готова. Можно править дальше — ответь на новый ролик.", force=True)
        except Exception as ex:
            traceback.print_exc()
            await e.reply("❌ Ошибка:\n" + str(ex)[-900:])


# ------------------------------------------------ просто текст без ответа
@client.on(events.NewMessage(incoming=True, func=lambda e: e.is_private and not e.is_reply and not is_video(e.message)
                             and not (e.raw_text or "").startswith("/")))
async def on_text(e):
    if not allowed(e.sender_id):
        return
    text = (e.raw_text or "").strip()
    if PREF_WORDS.match(text):  # «всегда делай…», «запомни…» — постоянные настройки
        reply, _ = await asyncio.to_thread(clipper.set_prefs_from_text, text)
        await e.reply("💾 " + reply + "\nПосмотреть всё: /style")
        return
    await e.reply("Пришли видео — сделаю варианты.\n"
                  "Поправить ролик — ответь (reply) на него текстом или голосом.\n"
                  "Запомнить на будущее — начни с «всегда…» или «запомни…».")


if __name__ == "__main__":
    clipper.check_ffmpeg()
    cleanup()
    client.start(bot_token=BOT_TOKEN)
    me = client.loop.run_until_complete(client.get_me())
    client.loop.run_until_complete(send_restart_note())
    print(f"Бот @{me.username} запущен. Не закрывай это окно. Остановить: Ctrl+C")
    if not ALLOWED:
        print("ВНИМАНИЕ: ALLOWED_USER_IDS пустой — ботом может пользоваться кто угодно.")
    client.run_until_disconnected()
