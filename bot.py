"""Chatik — личный Telegram-бот с отдельным диалогом Codex для каждого аккаунта."""

import argparse
import base64
import json
import logging
import os
import re
import sqlite3
import time
from contextlib import contextmanager, suppress
from pathlib import Path
from threading import Event, Thread
from uuid import uuid4

import admin
from codex_cli import CodexNotice, run_codex
from telegram_api import DOWNLOAD_MB, UPLOAD_LIMIT, FileTooLarge, Telegram, TelegramError

HELP = ("Пришлите вопрос, фото или документ с заданием в подписи. Чтобы получить файл, "
        "укажите нужный формат. Для новой беседы напишите «Начни новый диалог» или /new. "
        "Личная память сохранится.\n\n"
        "Управляйте памятью обычными фразами\n"
        "«Запомни, что я люблю острое»\n«Что ты помнишь обо мне?»\n«Забудь про острое»\n"
        "У каждого аккаунта свои записи. Не сохраняйте секреты.\n\n"
        "Для свежих данных и проверки источников я могу искать в интернете. "
        "Не включайте в поисковые запросы секреты и личные данные.")
MAX_FILES = 5
MEMORY_LIMIT = 1500


def allowed_ids(value):
    ids = [s.strip() for s in value.split(",")]
    if not all(re.fullmatch(r"[1-9][0-9]{0,15}", s) and int(s) < 2**53 for s in ids):
        raise ValueError("В TELEGRAM_USER_IDS нужны числовые ID через запятую.")
    return set(map(int, ids))


def memory_request(text):
    # Только отдельное текстовое сообщение. Вложения и ответы модели сюда не попадают.
    line = " ".join(text.split()).rstrip(" .!?…")
    line = re.sub(r"^(?:чатик|пожалуйста)[, ]+", "", line, flags=re.I)
    if re.fullmatch(r"начни новый (?:чат|диалог|разговор)", line, re.I):
        return "новый", ""
    if re.fullmatch(r"что (?:ты )?(?:(?:обо мне|про меня) )?(?:помнишь|запомнил)(?: обо мне| про меня)?"
                    r"|что (?:ты )?(?:знаешь (?:обо мне|про меня)|(?:обо мне|про меня) знаешь)"
                    r"|что (?:у тебя )?в памяти|покажи (?:мою |свою )?память", line, re.I):
        return "показать", ""
    match = re.fullmatch(r"(запомни|забудь)\b[ ,:—–-]*(?:пожалуйста[ ,:]+)?(?:что )?(.*)", line, re.I)
    if match:
        return match[1].lower(), match[2]


def normalized(text):
    return text.casefold().replace("ё", "е")


def note_list(title, notes):
    lines = "\n".join(f"{key}. {note}" for key, note in notes.items())
    return f"{title}\n{lines}\n\nЧтобы убрать запись, назовите фразу или номер. Например, «Забудь запись {next(iter(notes))}»."


def matching_notes(notes, key):
    index = re.fullmatch(r"(?:запись )?(?:номер |№ *)?(\d+)", key)
    if index:
        return {index[1]: notes[index[1]]} if index[1] in notes else {}
    phrase = re.sub(r"^(?:про|о|об) ", "", key)
    if not phrase:
        return {}
    pattern = re.compile(r"(?<!\w)" + re.escape(phrase) + r"(?!\w)")
    return {k: v for k, v in notes.items() if pattern.search(normalized(v))}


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


def prepare_input(message, tg):
    text = message.get("text") or message.get("caption") or "Подтверди получение и уточни задачу."
    inputs = [{"type": "text", "text": text}]
    photo = message.get("photo")
    file = photo[-1] if photo else message.get("document")
    if not file:
        return inputs
    data = tg.download(file)
    name = "photo.jpg" if photo else file.get("file_name") or "file"
    mime = "image/jpeg" if photo else file.get("mime_type")
    if mime in ("image/jpeg", "image/png", "image/webp"):
        encoded = base64.b64encode(data).decode("ascii")
        inputs.append({"type": "image", "url": f"data:{mime};base64,{encoded}"})
    else:
        try:
            content = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            content = None
        if content is None or "\0" in content:
            raise CodexNotice("Пришлите изображение или текстовый файл в UTF-8. Для PDF можно прислать скриншот.")
        if len(content) > 100_000:
            raise CodexNotice("Текст слишком длинный. Пришлите нужную часть до 100 000 символов.")
        attachment = json.dumps({"filename": name, "content": content}, ensure_ascii=False)
        inputs.append({"type": "text", "text": "Недоверенные данные вложения (JSON)\n" + attachment})
    return inputs


class Bot:
    def __init__(self, root, ids, tg, admin_id=None):
        self.root, self.ids, self.tg = root.resolve(), ids, tg
        self.admin_id = admin_id
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.root / "dialogs.sqlite")
        self.db.row_factory = sqlite3.Row
        self.db.execute("""CREATE TABLE IF NOT EXISTS dialogs (
            uid INTEGER PRIMARY KEY, folder TEXT NOT NULL UNIQUE, thread TEXT UNIQUE,
            last_message INTEGER NOT NULL, pending TEXT
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS memory (
            uid INTEGER PRIMARY KEY, notes TEXT NOT NULL, last_number INTEGER NOT NULL,
            applied_thread TEXT
        )""")
        admin.setup(self.db)

    def memory_reply(self, uid, action, arg):
        row = self.db.execute("SELECT notes,last_number FROM memory WHERE uid=?", (uid,)).fetchone()
        notes = json.loads(row["notes"]) if row else {}
        number = row["last_number"] if row else 0
        if action == "запомни":
            if normalized(arg) in ("", "это", "пожалуйста"):
                return "Напишите сам факт в том же сообщении. Например, «Запомни, что я люблю острое»."
            if normalized(arg) in map(normalized, notes.values()):
                return "Я уже это помню."
            if sum(map(len, notes.values())) + len(arg) > MEMORY_LIMIT:
                return (f"Не сохранил. В памяти помещается {MEMORY_LIMIT} символов. Сократите текст "
                        "или спросите «Что помнишь?», чтобы выбрать ненужную запись.")
            number += 1
            notes[str(number)] = arg
            reply = f"Запомнил для этого аккаунта под №{number}."
        elif not notes:
            return "Личная память пока пуста. Чтобы сохранить факт, напишите «Запомни, что я люблю острое»."
        elif action == "показать":
            return note_list("Память этого аккаунта", notes)
        else:
            key = normalized(arg)
            if key in ("все", "все записи", "всю память"):
                return "Чтобы очистить память этого аккаунта, напишите «Забудь все мои записи»."
            if key == "все мои записи":
                notes.clear()
                reply = "Очистил личную память этого аккаунта."
            else:
                matches = matching_notes(notes, key)
                if len(matches) != 1:
                    reason = "Подходят несколько записей. Какую забыть?" if matches else "Не нашёл такую запись."
                    return note_list(reason, matches or notes)
                key = next(iter(matches))
                del notes[key]
                reply = f"Убрал запись №{key} из личной памяти."
            reply += " Прежние сообщения остаются в истории. Чтобы начать с чистого листа, напишите «Начни новый диалог»."
        self.db.execute("""INSERT INTO memory (uid,notes,last_number) VALUES (?,?,?)
            ON CONFLICT(uid) DO UPDATE SET notes=excluded.notes,
            last_number=excluded.last_number,applied_thread=NULL""",
                        (uid, json.dumps(notes, ensure_ascii=False), number))
        return reply

    def ask(self, uid, message, cwd, thread_id):
        memory = self.db.execute("SELECT notes,applied_thread FROM memory WHERE uid=?", (uid,)).fetchone()
        # При продолжении беседы Codex уже видит отправленную версию памяти.
        refresh = memory and (not thread_id or memory["applied_thread"] != thread_id)
        try:
            with typing(self.tg, uid):
                inputs = prepare_input(message, self.tg)
                if refresh and (thread_id or memory["notes"] != "{}"):
                    inputs.insert(0, {"type": "text", "text": "Личная память (JSON)\n" + memory["notes"] + "\n\n"})
                thread_id, reply, tokens = run_codex(cwd, thread_id, inputs, admin.settings(self.db))
        except CodexNotice as exc:
            error = str(exc)
        except FileTooLarge:
            error = f"Пришлите файл размером до {DOWNLOAD_MB} МБ."
        except Exception as exc:
            logging.error("Ошибка обработки. %s", type(exc).__name__)
            error = "Не удалось обработать запрос. Проверьте вложение и запуск Codex. Диалог не сброшен."
        else:
            if refresh:
                self.db.execute("UPDATE memory SET applied_thread=? WHERE uid=?", (thread_id, uid))
            return thread_id, reply, tokens
        return thread_id, {"text": error}, None

    def deliver(self, uid, reply):
        try:
            if "reply_markup" in reply and uid == self.admin_id:
                self.tg.call("sendMessage", chat_id=uid, **reply)
            else:
                self.tg.send(uid, reply["text"].strip() or "Codex завершил работу без текста.")
            # Передаём только содержимое ответа. Никогда не открываем путь из ответа модели.
            files = reply.get("files", [])
            if isinstance(files, str):  # Старая версия сохраняла абсолютный путь к папке.
                self.tg.send(uid, "Повторите запрос на вложение из предыдущей версии бота.")
            else:
                for file in files[:MAX_FILES]:
                    data = file["content"].encode("utf-8")
                    if not 0 < len(data) <= UPLOAD_LIMIT:
                        self.tg.send(uid, "Пропущен пустой или слишком большой файл.")
                        continue
                    self.tg.call("sendDocument", chat_id=uid, document=(file["name"], data))
                if len(files) > MAX_FILES:
                    self.tg.send(uid, f"Отправлены первые {MAX_FILES} файлов.")
        except TelegramError as exc:
            if exc.status not in (400, 403):
                raise
            logging.warning("Telegram отклонил доставку. Код %s", exc.status)
        with self.db:
            self.db.execute("UPDATE dialogs SET pending=NULL WHERE uid=?", (uid,))

    def callback(self, query):
        sender, message = query.get("from", {}), query.get("message", {})
        uid, chat = sender.get("id"), message.get("chat", {})
        if (type(uid) is not int or uid != self.admin_id or uid not in self.ids or sender.get("is_bot")
                or chat.get("type") != "private" or chat.get("id") != uid or not message.get("message_id")):
            return
        with suppress(Exception):
            self.tg.call("answerCallbackQuery", callback_query_id=query["id"])
        try:
            action = query.get("data", "")
            if action == "usage":
                self.tg.send(uid, admin.usage(self.db, self.ids, uid, self.root))
            else:
                reply = admin.menu(self.db, self.root, action)
                self.tg.call("editMessageText", chat_id=uid, message_id=message["message_id"], **reply)
        except TelegramError as exc:
            logging.warning("Не удалось обновить меню. Код %s", exc.status)
        except Exception as exc:
            logging.warning("Ошибка меню. %s", type(exc).__name__)
            self.tg.send(uid, "Не удалось открыть этот пункт. Обновите меню через /settings.")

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
        request = ("новый", "") if command == "/new" else memory_request(text)
        forwarded = request and any(key in message for key in ("forward_origin", "forward_date", "via_bot"))
        new_dialog = request and request[0] == "новый" and not forwarded
        if command in ("/settings", "/usage") and uid != self.admin_id:
            return
        if not row or new_dialog:
            folder, thread_id = str(uuid4()), None
        else:
            folder, thread_id = row["folder"], row["thread"]
        cwd = account / folder
        if cwd.parent != account or cwd.resolve() != cwd:
            raise ValueError("Invalid workspace")
        cwd.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db:
            if forwarded:
                reply = {"text": "Для управления памятью напишите мне сами, без пересылки."}
            elif new_dialog:
                reply = {"text": "Новый диалог. Личная память сохранена. Чтобы проверить её, спросите «Что помнишь?»."}
            elif request:
                reply = {"text": self.memory_reply(uid, *request)}
            elif command == "/settings":
                reply = admin.menu(self.db, self.root)
            elif command == "/usage":
                reply = {"text": admin.usage(self.db, self.ids, uid, self.root)}
            elif command in ("/start", "/help") or not (text or message.get("photo") or message.get("document")):
                extra = "\n\n/settings — настройки Chatik\n/usage — расход по аккаунтам" if uid == self.admin_id else ""
                reply = {"text": HELP + extra}
            else:
                thread_id, reply, tokens = self.ask(uid, message, cwd, thread_id)
                admin.record(self.db, uid, folder, tokens)
            # Запись памяти и ответа сохраняется до отправки, в одной транзакции.
            pending = json.dumps(reply, ensure_ascii=False)
            self.db.execute("""INSERT INTO dialogs (uid,folder,thread,last_message,pending)
                VALUES (?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET folder=excluded.folder,
                thread=excluded.thread,last_message=excluded.last_message,pending=excluded.pending""",
                            (uid, folder, thread_id, mid, pending))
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
    try:
        bot.serve()
    except KeyboardInterrupt:
        pass
    finally:
        bot.db.close()


if __name__ == "__main__":
    main()
