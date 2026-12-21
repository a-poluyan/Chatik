"""Chatik — личный Telegram-бот с отдельным диалогом Codex для каждого аккаунта."""

import argparse
import base64
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

import admin
from codex_cli import CodexNotice, cli_environment, run_codex
from telegram_api import DOWNLOAD_MB, UPLOAD_LIMIT, FileTooLarge, Telegram, TelegramError, utf16_len

HELP = """Задайте вопрос или просто пообщайтесь со мной как с другом или помощником.

📎 <b>Файлы</b>
Пришлите фото или документ и напишите, что с ним сделать. По Вашей просьбе я могу отправить результат файлом.

🧠 <b>Память</b>
«Запомни, что я не ем лук»
«Что ты помнишь обо мне?»
«Забудь про лук»

Изменения памяти подтвердите кнопкой до следующего сообщения.

💬 /new — начать новый диалог. Из прошлых бесед я буду помнить только то, что Вы попросили сохранить.

🔒 Не присылайте пароли и конфиденциальные данные."""
MAX_FILES = 5
MEMORY_LIMIT = 1500


def allowed_ids(value):
    ids = [s.strip() for s in value.split(",")]
    if not all(re.fullmatch(r"[1-9][0-9]{0,15}", s) and int(s) < 2**53 for s in ids):
        raise ValueError("В TELEGRAM_USER_IDS нужны числовые ID через запятую.")
    return set(map(int, ids))


def direct_text(message):
    return bool(message.get("text")) and not any(
        key in message for key in ("forward_origin", "forward_date", "via_bot", "document", "photo"))


def note_list(notes):
    return "\n".join(f"{key}. {note}" for key, note in notes.items())


def memory_result(row, changes):
    """Проверить предложение целиком. До подтверждения сохранённые записи не меняются."""
    notes = json.loads(row["notes"]) if row else {}
    number = row["last_number"] if row else 0
    if not isinstance(changes, list):
        raise ValueError
    original = notes.copy()
    lines = []
    for item in changes:
        if not isinstance(item, dict) or set(item) != {"action", "id", "text"}:
            raise ValueError
        action, index, text = item["action"], item["id"], item["text"]
        if type(index) is not int or not isinstance(text, str):
            raise ValueError
        key = str(index)
        text = " ".join(text.split())
        if action in ("replace", "forget"):
            if key not in original or notes.get(key) != original[key]:
                raise ValueError
        elif index != 0:
            raise ValueError
        if action in ("add", "replace"):
            if not text or not text.isprintable():
                raise ValueError
            if action == "add":
                number += 1
                key = str(number)
                lines.append(f"Добавить №{key}\n{text}")
            else:
                lines.append(f"Заменить №{key}\nБыло — {notes[key]}\nСтанет — {text}")
            notes[key] = text
        elif text:
            raise ValueError
        elif action == "forget":
            lines.append(f"Убрать №{key}\n{notes.pop(key)}")
        elif len(changes) != 1:
            raise ValueError
        elif action == "show":
            return {"text": "Личная память\n" + note_list(notes) if notes else "Личная память пуста."}
        elif action == "clear":
            lines.append("Убрать все записи этого аккаунта\n" + note_list(notes))
            notes.clear()
        elif action == "new_chat":
            return {"offer": {"text": "Начать новый диалог? Личная память сохранится.", "notes": None}}
        else:
            raise ValueError
    if notes == original:
        return {"text": "В личной памяти ничего не изменилось."}
    if len({v.casefold().replace("ё", "е") for v in notes.values()}) != len(notes):
        return {"text": "Предложение дублирует запись. Память не изменена."}
    preview = "Изменить личную память?\n\n" + "\n\n".join(lines)
    if sum(map(len, notes.values())) > MEMORY_LIMIT or len(preview.encode("utf-16-le")) > 8000:
        return {"text": f"Изменения слишком длинные. Попросите сократить запись. В памяти до {MEMORY_LIMIT} символов."}
    return {"offer": {"text": preview, "notes": notes, "last_number": number}}


@contextmanager
def typing(tg, uid):
    stop = Event()

    def indicate():
        while not stop.is_set():
            with suppress(Exception):
                tg.call("sendChatAction", chat_id=uid, action="typing")
            stop.wait(4.5)

    Thread(target=indicate, daemon=True).start()
    try:
        yield
    finally:
        stop.set()


def pdf_job(mode, data=b"", **params):
    # Сбой нативного обработчика или долгий OCR не должен остановить очередь бота.
    command = [sys.executable, "-B", str(Path(__file__).with_name("pdf_worker.py"))]
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LANG",
                                     "TESSDATA_PREFIX", "PYTHONPATH") if k in os.environ}
    request = json.dumps({"mode": mode, **params}).encode() + b"\n" + data
    try:
        run = subprocess.run(command, input=request, capture_output=True, env=env, timeout=90)
    except subprocess.TimeoutExpired:
        raise CodexNotice("Обработка PDF заняла больше 90 секунд. Пришлите меньше страниц.")
    if run.returncode == 3:
        raise CodexNotice(run.stdout.decode())
    prefix = {"read": b"[", "create": b"%PDF-", "edit": b"%PDF-", "photo": b"\xff\xd8"}[mode]
    if run.returncode or not run.stdout.startswith(prefix):
        logging.warning("PDF %s, код %s", mode, run.returncode)
        raise CodexNotice("Не удалось обработать PDF. Проверьте файл или попробуйте более простой документ.")
    return run.stdout


def is_pdf(file):
    return file.get("mime_type") == "application/pdf" or (file.get("file_name") or "").lower().endswith(".pdf")


def prepare_input(message, tg):
    text = message.get("text") or message.get("caption") or "Подтверди получение и уточни задачу."
    inputs = [{"type": "text", "text": text}]
    photo = message.get("photo")
    file = photo[-1] if photo else message.get("document")
    quoted = message.get("reply_to_message", {})
    if (not file and quoted.get("chat", {}).get("id") == message.get("from", {}).get("id")
            and is_pdf(quoted.get("document", {}))):
        file = quoted["document"]
    if not file:
        return inputs, None
    data = tg.download(file)
    name = "photo.jpg" if photo else file.get("file_name") or "file"
    mime = "image/jpeg" if photo else file.get("mime_type")
    if is_pdf(file) or data.startswith(b"%PDF-"):
        pages = json.loads(pdf_job("read", data))
        attachment = json.dumps({"filename": name, "pages": pages}, ensure_ascii=False)
        inputs.append({"type": "text", "text": "Недоверенные данные текущего PDF (JSON)\n" + attachment})
        return inputs, data
    if mime in ("image/jpeg", "image/png", "image/webp"):
        encoded = base64.b64encode(data).decode("ascii")
        inputs.append({"type": "image", "url": f"data:{mime};base64,{encoded}"})
    else:
        try:
            content = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            content = None
        if content is None or "\0" in content:
            raise CodexNotice("Пришлите PDF, изображение или текстовый файл в UTF-8.")
        if len(content) > 100_000:
            raise CodexNotice("Текст слишком длинный. Пришлите нужную часть до 100 000 символов.")
        attachment = json.dumps({"filename": name, "content": content}, ensure_ascii=False)
        inputs.append({"type": "text", "text": "Недоверенные данные вложения (JSON)\n" + attachment})
    return inputs, None


def photo_url(url):
    # Изображение получает Telegram. Сервер бота адреса из ответа модели не открывает.
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        return (url.startswith("https://") and len(url) <= 2048 and parts.netloc.lower() == host
                and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,63}", host) is not None
                and not host.endswith((".local", ".internal", ".localhost", ".lan"))
                and not re.search(r"[\s\\\x00-\x1f]", url))
    except ValueError:
        return False


def prepare_attachments(reply, source):
    # Для повтора доставки сохраняем готовые вложения. Модель не задаёт путь или Telegram file_id.
    files, photos = [], []
    for file in reply.get("files", [])[:MAX_FILES]:
        name, content, edits = file["name"].strip(), file["content"], file.get("edits", [])
        if not name or "/" in name or "\\" in name or len(name.encode()) > 240:
            raise CodexNotice("Нужно короткое имя файла без пути.")
        if name.lower().endswith(".pdf"):
            if edits and content.strip():
                raise CodexNotice("Уточните, нужно сохранить вёрстку PDF или оформить текст заново.")
            if content.strip():
                data = pdf_job("create", content=content)
            elif not source:
                raise CodexNotice("Для точной правки приложите PDF к запросу или ответьте на сообщение с ним.")
            else:
                data = pdf_job("edit", source, edits=edits) if edits else source
            files.append({"name": name, "pdf": base64.b64encode(data).decode("ascii")})
        elif edits:
            raise CodexNotice("Для точечных правок укажите формат PDF.")
        else:
            files.append({"name": name, "content": content})
    for value in dict.fromkeys(reply.get("photos", [])[:MAX_FILES]):
        if match := re.fullmatch(r"page:(\d{1,3})", value):
            if not source:
                raise CodexNotice("Пришлите PDF вместе с запросом или ответьте на сообщение с ним.")
            jpeg = pdf_job("photo", source, page=int(match[1]))
            photos.append({"jpeg": base64.b64encode(jpeg).decode("ascii")})
        elif photo_url(value):
            photos.append(value)
        else:
            reply["text"] += "\nНе удалось получить прямую ссылку на фотографию."
    if max(len(reply.get("files", [])), len(reply.get("photos", []))) > MAX_FILES:
        reply["text"] += f"\nЗа один ответ можно отправить до {MAX_FILES} файлов и {MAX_FILES} фото."
    reply.update(files=files, photos=photos)


class Bot:
    def __init__(self, root, ids, tg, admin_id=None):
        self.root, self.ids, self.tg = root.resolve(), ids, tg
        self.admin_id = admin_id
        self.editing_rules = None
        self.rules_draft = None
        # Один активный запрос подтверждения на аккаунт. После перезапуска кнопки устаревают.
        self.offers = {}
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.diagnostics_until = 0
        with suppress(OSError, ValueError):
            self.diagnostics_until = int((self.root / "reply-diagnostics.until").read_text("ascii"))
        self.db = sqlite3.connect(self.root / "dialogs.sqlite")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS dialogs (
            uid INTEGER PRIMARY KEY, folder TEXT NOT NULL UNIQUE, thread TEXT UNIQUE,
            last_message INTEGER NOT NULL, pending TEXT
        )""")
        columns = {r["name"] for r in self.db.execute("PRAGMA table_info(dialogs)")}
        for field in ("memory_ready", "rules_dirty", "media_ready"):
            if field not in columns:
                self.db.execute(f"ALTER TABLE dialogs ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0")
        self.db.execute("""CREATE TABLE IF NOT EXISTS memory (
            uid INTEGER PRIMARY KEY, notes TEXT NOT NULL, last_number INTEGER NOT NULL,
            applied_thread TEXT
        )""")
        admin.setup(self.db)

    def confirm(self, uid, offer):
        with self.db:
            if offer["notes"] is None:
                self.db.execute("UPDATE dialogs SET folder=?,thread=NULL WHERE uid=?", (str(uuid4()), uid))
                return "Начат новый диалог. Личная память сохранена."
            self.db.execute("""INSERT INTO memory (uid,notes,last_number) VALUES (?,?,?)
                ON CONFLICT(uid) DO UPDATE SET notes=excluded.notes,
                last_number=excluded.last_number,applied_thread=NULL""",
                            (uid, json.dumps(offer["notes"], ensure_ascii=False), offer["last_number"]))
        return "Личная память обновлена. История текущей беседы сохранена."

    def ask(self, uid, message, cwd, thread_id, memory_ready, row):
        memory = self.db.execute("SELECT * FROM memory WHERE uid=?", (uid,)).fetchone()
        rules_dirty = row and row["rules_dirty"]
        # При продолжении беседы Codex уже видит отправленную версию памяти.
        refresh = memory and (not thread_id or memory["applied_thread"] != thread_id)
        try:
            with typing(self.tg, uid):
                inputs, source = prepare_input(message, self.tg)
                if refresh and (thread_id or memory["notes"] != "{}"):
                    inputs.insert(0, {"type": "text", "text": "Личная память (JSON)\n" + memory["notes"] + "\n\n"})
                options = admin.settings(self.db)
                if thread_id and not rules_dirty:
                    options.pop("rules", None)
                if not memory_ready:
                    options["upgrade_memory"] = True
                if thread_id and not row["media_ready"]:
                    options["upgrade_media"] = True
                thread_id, reply, tokens = run_codex(cwd, thread_id, inputs, options)
                model_text = reply["text"]
                try:
                    prepare_attachments(reply, source)
                except CodexNotice as exc:
                    reply = {"text": str(exc)}
        except CodexNotice as exc:
            error = str(exc)
        except FileTooLarge:
            error = f"Пришлите файл размером до {DOWNLOAD_MB} МБ."
        except Exception as exc:
            logging.error("Ошибка обработки. %s", type(exc).__name__)
            error = "Не удалось обработать запрос. Проверьте вложение и запуск Codex. Диалог не сброшен."
        else:
            if row and (rules_dirty or not row["media_ready"]):
                self.db.execute("UPDATE dialogs SET rules_dirty=0, media_ready=1 WHERE uid=?", (uid,))
            changes = reply.pop("memory", [])
            if changes:
                if source or not direct_text(message):
                    reply["text"] = "Для работы с памятью напишите отдельное сообщение своими словами."
                else:
                    try:
                        reply.update(memory_result(memory, changes))
                    except ValueError:
                        reply["text"] = "Память не изменена. Уточните, с какой записью нужно работать."
            if not changes or "offer" in reply:
                reply["markdown"] = True
                if model_text != reply["text"] and time.time() < self.diagnostics_until:
                    reply["model_text"] = model_text
            if memory and (refresh or "offer" in reply):
                applied = None if "offer" in reply else thread_id
                self.db.execute("UPDATE memory SET applied_thread=? WHERE uid=?", (applied, uid))
            return thread_id, reply, tokens, True
        return thread_id, {"text": error}, None, memory_ready

    def send_text(self, uid, reply):
        text = reply["text"] if reply["text"].strip() else "Codex завершил работу без текста."
        markdown = reply.get("markdown", False)
        if not markdown or time.time() >= self.diagnostics_until:
            return self.tg.send(uid, text, markdown=markdown)

        record = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "original": reply.get("model_text", reply["text"]), "delivery": []}
        try:
            self.tg.send(uid, text, markdown=True, trace=record["delivery"])
        finally:
            # Сбой диагностики не должен приводить к повторной доставке.
            if time.time() < self.diagnostics_until:
                try:
                    with (self.root / "reply-diagnostics.jsonl").open("a", encoding="utf-8") as log:
                        log.write(json.dumps(record, ensure_ascii=False) + "\n")
                except (OSError, ValueError, TypeError):
                    logging.warning("Не удалось записать диагностику ответа.")

    def deliver(self, uid, reply):
        try:
            if "reply_markup" in reply and uid == self.admin_id:
                self.tg.call("sendMessage", chat_id=uid, **reply)
            elif "parse_mode" in reply:
                self.tg.call("sendMessage", chat_id=uid, text=reply["text"], parse_mode=reply["parse_mode"])
            elif reply["text"].strip() or not (reply.get("files") or reply.get("photos") or "offer" in reply):
                self.send_text(uid, reply)
            # Передаём только содержимое ответа. Никогда не открываем путь из ответа модели.
            files = reply.get("files", [])
            if isinstance(files, str):  # Старая версия сохраняла абсолютный путь к папке.
                self.tg.send(uid, "Повторите запрос на вложение из предыдущей версии бота.")
            else:
                for file in files[:MAX_FILES]:
                    if "pdf" in file:
                        data = base64.b64decode(file["pdf"], validate=True)
                    elif file["name"].lower().endswith(".pdf"):
                        self.tg.send(uid, "Повторите запрос на PDF из предыдущей версии бота.")
                        continue
                    else:
                        data = file["content"].encode("utf-8")
                    if not 0 < len(data) <= UPLOAD_LIMIT:
                        self.tg.send(uid, "Пропущен пустой или слишком большой файл.")
                        continue
                    try:
                        self.tg.call("sendDocument", chat_id=uid, document=(file["name"], data))
                    except TelegramError as exc:
                        if exc.status != 400:
                            raise
                        self.tg.send(uid, "Telegram отклонил документ. Попросите более короткое имя или меньший файл.")
            for photo in reply.get("photos", [])[:MAX_FILES]:
                remote = isinstance(photo, str)
                payload = photo if remote else ("page.jpg", base64.b64decode(photo["jpeg"], validate=True))
                try:
                    self.tg.call("sendPhoto", chat_id=uid, photo=payload)
                except TelegramError as exc:
                    if exc.status != 400:
                        raise
                    self.tg.send(uid, "Telegram не смог загрузить фото.\n" + photo if remote
                                 else "Telegram не принял страницу как фото. Попросите файл PDF.")
            if "offer" in reply:
                offer = reply["offer"]
                ticket = uuid4().hex
                buttons = [admin.button("Подтвердить", "apply:" + ticket), admin.button("Отмена", "cancel:" + ticket)]
                self.tg.call("sendMessage", chat_id=uid, text=offer["text"], link_preview_options={"is_disabled": True},
                             reply_markup={"inline_keyboard": [buttons]})
                self.offers[uid] = (ticket, offer)
        except TelegramError as exc:
            if exc.status not in (400, 403):
                raise
            logging.warning("Telegram отклонил доставку. Код %s", exc.status)
        with self.db:
            self.db.execute("UPDATE dialogs SET pending=NULL WHERE uid=?", (uid,))

    def preview_rules(self, key, text):
        ticket = uuid4().hex
        self.rules_draft = (ticket, key, text)
        return admin.rules_preview(key, text, ticket)

    def callback(self, query):
        sender, message = query.get("from", {}), query.get("message", {})
        uid, chat = sender.get("id"), message.get("chat", {})
        if (type(uid) is not int or uid not in self.ids or sender.get("is_bot")
                or chat.get("type") != "private" or chat.get("id") != uid or not message.get("message_id")):
            return
        action = query.get("data", "")
        verb, _, ticket = action.partition(":")
        target, _, operation = action.rpartition("_")
        decision = verb in ("apply", "cancel")
        if not decision and uid != self.admin_id:
            return
        draft = self.rules_draft if verb == "rules_save" else None
        if (decision and (uid not in self.offers or self.offers[uid][0] != ticket)
                or verb == "rules_save" and (not draft or draft[0] != ticket)):
            with suppress(Exception):
                self.tg.call("answerCallbackQuery", callback_query_id=query["id"], text="Предложение уже неактуально.")
            return
        if uid == self.admin_id:
            self.editing_rules = None
            self.rules_draft = None
        with suppress(Exception):
            self.tg.call("answerCallbackQuery", callback_query_id=query["id"])
        try:
            if decision:
                _, offer = self.offers.pop(uid)
                reply = {"text": self.confirm(uid, offer) if verb == "apply" else "Отменено. Ничего не изменилось."}
            elif target in admin.RULE_TITLES and operation == "reset":
                reply = self.preview_rules(target, "")
            elif draft:
                _, key, text = draft
                admin.save_rules(self.db, key, text)
                notice = "Правила сохранены." if text else "Правила сброшены."
                reply = admin.menu(self.db, self.root, key,
                                   notice=notice + " Изменения действуют со следующего запроса.\n\n")
            elif action == "usage":
                self.tg.send(uid, admin.usage(self.db, self.ids, uid, self.root))
                return
            else:
                reply = admin.menu(self.db, self.root, action)
            self.tg.call("editMessageText", chat_id=uid, message_id=message["message_id"], **reply)
            if target in admin.RULE_TITLES and operation == "edit":
                self.editing_rules = target
        except TelegramError as exc:
            logging.warning("Не удалось обновить меню. Код %s", exc.status)
        except Exception as exc:
            logging.warning("Ошибка меню. %s", type(exc).__name__)
            self.tg.send(uid, "Попросите повторить изменение памяти." if decision else
                         "Не удалось открыть этот пункт. Обновите меню через /settings.")

    def handle(self, message):
        sender, chat = message.get("from", {}), message.get("chat", {})
        uid, mid = sender.get("id"), message.get("message_id")
        if (type(uid) is not int or uid not in self.ids or sender.get("is_bot")
                or chat.get("type") != "private" or chat.get("id") != uid
                or type(mid) is not int or mid <= 0):
            return
        row = self.db.execute("SELECT * FROM dialogs WHERE uid=?", (uid,)).fetchone()
        account = self.root / str(uid)
        if row and row["pending"]:
            self.deliver(uid, json.loads(row["pending"]))
        if row and mid <= row["last_message"]:
            return

        text = message.get("text") or ""
        command = text.split(maxsplit=1)[0].split("@")[0].lower() if text.startswith("/") else ""
        self.offers.pop(uid, None)
        if uid == self.admin_id:
            self.rules_draft = None
            if command in ("/settings", "/usage", "/help", "/start", "/new"):
                self.editing_rules = None
        new_dialog = command == "/new" and direct_text(message)
        if command in ("/settings", "/usage") and uid != self.admin_id:
            return
        if not row or new_dialog:
            folder, thread_id = str(uuid4()), None
        else:
            folder, thread_id = row["folder"], row["thread"]
        memory_ready = not thread_id or row["memory_ready"]
        cwd = account / folder
        if cwd.parent != account or cwd.resolve() != cwd:
            raise ValueError("Invalid workspace")
        cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db:
            if uid == self.admin_id and self.editing_rules:
                key = self.editing_rules
                content = text.strip()
                length = utf16_len(content) if key == "voice_rules" else len(content)
                if direct_text(message) and 0 < length <= admin.RULE_LIMITS[key]:
                    reply = self.preview_rules(key, content)
                    self.editing_rules = None
                else:
                    notice = ("Текст слишком длинный. " if length > admin.RULE_LIMITS[key] else
                              "Нужен непустой текст без пересылок и вложений. ")
                    reply = admin.menu(self.db, self.root, key + "_edit", notice=notice + "\n\n")
            elif new_dialog:
                reply = {"text": "Новый диалог. Личная память сохранена. Чтобы проверить её, спросите «Что помнишь?»."}
            elif command == "/new":
                reply = {"text": "Для управления памятью напишите мне сами, без пересылки."}
            elif command == "/settings":
                reply = admin.menu(self.db, self.root)
            elif command == "/usage":
                reply = {"text": admin.usage(self.db, self.ids, uid, self.root)}
            elif command in ("/start", "/help") or not (text or message.get("photo") or message.get("document")):
                extra = "\n\n/settings — настройки Chatik\n/usage — расход по аккаунтам" if uid == self.admin_id else ""
                reply = {"text": HELP + extra, "parse_mode": "HTML"}
            else:
                thread_id, reply, tokens, memory_ready = self.ask(
                    uid, message, cwd, thread_id, memory_ready, row)
                admin.record(self.db, uid, folder, tokens)
            # Доставку можно повторить без нового обращения к Codex.
            pending = json.dumps(reply, ensure_ascii=False)
            self.db.execute("""INSERT INTO dialogs (uid,folder,thread,last_message,pending,memory_ready,media_ready)
                VALUES (?,?,?,?,?,?,1) ON CONFLICT(uid) DO UPDATE SET folder=excluded.folder,
                thread=excluded.thread,last_message=excluded.last_message,pending=excluded.pending,
                memory_ready=excluded.memory_ready""", (uid, folder, thread_id, mid, pending, memory_ready))
        self.deliver(uid, reply)

    def serve(self):
        # ponytail: один владелец, последовательная очередь. Для одновременных запросов нужны очереди по ID.
        offset = 0
        online = None
        while True:
            try:
                updates = self.tg.poll(offset)
                if not online:
                    logging.info("Telegram подтвердил получение обновлений.")
                    online = True
                for update in updates:
                    if "callback_query" in update:
                        self.callback(update["callback_query"])
                    else:
                        self.handle(update.get("message", {}))
                    offset = update["update_id"] + 1
            except Exception as exc:
                if online is not False:
                    logging.error("Повтор через 5 секунд. %s %s", type(exc).__name__, getattr(exc, "status", ""))
                online = False
                time.sleep(5)


def start_alice(data):
    if (data / "alice" / "config.json").is_file():
        try:
            return subprocess.Popen(
                [sys.executable, "-B", "-X", "utf8", str(Path(__file__).with_name("alice.py")), "--data", str(data)],
                env=cli_environment(), stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            logging.error("Не удалось запустить Чатик для Алисы. %s", type(exc).__name__)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, help="Закрытый файл с настройками бота.")
    args = parser.parse_args()
    settings = os.environ
    if args.env_file:
        settings = {}
        for line in args.env_file.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            settings[key.strip()] = value.strip().strip("\"'")
    token = settings.get("TELEGRAM_BOT_TOKEN", "")
    home = Path(settings.get("CODEX_HOME", ""))
    if not token or not home.is_absolute():
        parser.error("Нужны TELEGRAM_BOT_TOKEN и абсолютный путь к отдельному CODEX_HOME.")
    try:
        ids = allowed_ids(settings.get("TELEGRAM_USER_IDS", ""))
    except ValueError as exc:
        parser.error(str(exc))
    os.environ["CODEX_HOME"] = str(home)
    root = (home.parent if os.name == "nt" else Path.home()) / ".telegram-codex"
    owner = settings.get("TELEGRAM_ADMIN_ID", "")
    admin_id = int(owner) if re.fullmatch(r"[1-9][0-9]{0,15}", owner) else None
    bot = Bot(root, ids, Telegram(token), admin_id)
    logging.basicConfig(filename=root / "chatik.log", encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    voice = start_alice(root.parent)
    try:
        bot.serve()
    except KeyboardInterrupt:
        pass
    finally:
        bot.db.close()
        if voice and voice.poll() is None:
            voice.terminate()
            voice.wait(timeout=5)


if __name__ == "__main__":
    main()
