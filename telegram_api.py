"""Клиент Telegram Bot API без сторонних библиотек."""

import json
import re
import secrets
import time
from http.client import HTTPSConnection

DOWNLOAD_MB, UPLOAD_MB = 20, 50
DOWNLOAD_LIMIT = DOWNLOAD_MB * 1024 * 1024
UPLOAD_LIMIT = UPLOAD_MB * 1024 * 1024
RICH_LIMIT = 32768
MARKUP = re.compile(r"^[ \t]*(?:#{1,6}\s|>|[-+]\s)|[*`]|(?<!\w)_(?=\S)|\]\(|~~", re.MULTILINE)


class TelegramError(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


class FileTooLarge(Exception):
    pass


class Telegram:
    def __init__(self, token):
        self._base = "/bot" + token + "/"

    @staticmethod
    def _request(path, body=None, headers=None, timeout=90):
        conn = HTTPSConnection("api.telegram.org", timeout=timeout)
        try:
            conn.request("GET" if body is None else "POST", path, body, headers or {})
            response = conn.getresponse()
            if response.status == 200 and body is None:
                return response.read(DOWNLOAD_LIMIT + 1)
            if body is None or response.status not in (200, 429):
                raise TelegramError(response.status)
            return json.load(response)
        finally:
            conn.close()

    def call(self, method, **fields):
        key = {"sendDocument": "document", "sendPhoto": "photo"}.get(method)
        if isinstance(fields.get(key), tuple):
            body, headers = multipart(fields["chat_id"], key, *fields[key])
        else:
            body, headers = json.dumps(fields).encode(), {"Content-Type": "application/json"}
        typing = method == "sendChatAction"
        for attempt in range(2):
            result = self._request(self._base + method, body, headers, 4 if typing else 90)
            if result.get("ok"):
                return result["result"]
            delay = result.get("parameters", {}).get("retry_after")
            if result.get("error_code") != 429 or attempt or typing or not delay:
                raise TelegramError(result.get("error_code"))
            time.sleep(delay)

    def poll(self, offset):
        return self.call("getUpdates", offset=offset, timeout=30, allowed_updates=["message", "callback_query"])

    def send(self, uid, text, *, markdown=False, trace=None):
        def post(method, **fields):
            if trace is not None:
                attempt = {"method": method, "sent": fields.get("text") or fields["rich_message"]["markdown"]}
                trace.append(attempt)
            try:
                result = self.call(method, chat_id=uid, **fields)
            except Exception as exc:
                if trace is not None:
                    attempt["error"] = exc.status if isinstance(exc, TelegramError) else type(exc).__name__
                raise
            if trace is not None:
                attempt["telegram"] = diagnostic_text(result)
            return result

        if markdown and (rich := reply_markdown(text)):
            try:
                return post("sendRichMessage", rich_message={"markdown": rich})
            except TelegramError as exc:
                # Только явный отказ. После сетевого сбоя сообщение уже могло дойти.
                if exc.status not in (400, 404):
                    raise
        for start in range(0, len(text), 4000):
            part = text[start:start + 4000]
            if part.strip():
                post("sendMessage", text=part, link_preview_options={"is_disabled": True})

    def download(self, attachment):
        if attachment.get("file_size", 0) > DOWNLOAD_LIMIT:
            raise FileTooLarge
        meta = self.call("getFile", file_id=attachment["file_id"])
        if meta.get("file_size", 0) > DOWNLOAD_LIMIT:
            raise FileTooLarge
        path = meta["file_path"]
        if not path or ".." in path:
            raise ValueError("Invalid Telegram file path")
        data = self._request("/file" + self._base + path)
        if len(data) > DOWNLOAD_LIMIT:
            raise FileTooLarge
        if "file_size" in meta and len(data) != meta["file_size"]:
            raise OSError("Incomplete download")
        return data


def diagnostic_text(value):
    """Только текст и разметка, без адресата, отправителя и метаданных профиля."""
    if isinstance(value, list):
        return [diagnostic_text(item) for item in value]
    if isinstance(value, dict):
        return {k: diagnostic_text(v) for k, v in value.items()
                if k in ("text", "entities", "rich_message", "blocks", "type", "offset", "length",
                         "items", "cells", "rows", "language", "size")}
    return value


def reply_markdown(text):
    """Подготовить ответ для Rich Markdown или оставить обычную доставку."""
    if len(text) > RICH_LIMIT or not MARKUP.search(text):
        return None
    parts = re.split(r"(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`)", text)
    for i in range(0, len(parts), 2):
        # Код оставляем как есть. В тексте не включаем HTML и загрузку медиа.
        plain = parts[i].replace("<", "&lt;").replace("![", "&#33;[")
        # В Rich Markdown одиночный перенос без двух пробелов превращается в пробел.
        plain = re.sub(r"(?<![\r\n\\])(?<!  )(\r?\n)(?!\r?\n)", r"  \1", plain)
        # Telegram убирает обычные пробелы в начале строки перед маркером.
        plain = re.sub(r"(?m)^[ \t]+(?=• )", lambda m: "\u00a0" * len(m[0].expandtabs(4)), plain)
        parts[i] = re.sub(r"\\\*\\\*([^*\n]+?)\\\*\\\*", r"**\1**", plain)
    rich = "".join(parts)
    # При неоднозначных границах кода не разрешаем модели создавать кнопки и вложения.
    if re.search(r"!\[|<(?:tg-|img\b|video\b|audio\b)", rich, re.IGNORECASE):
        return None
    return rich


def multipart(uid, key, name, data):
    name = re.sub(r'[^\w. ()-]', '_', name)
    mime = "image/jpeg" if key == "photo" else (
        "application/pdf" if name.lower().endswith(".pdf") else "application/octet-stream")
    boundary = secrets.token_hex(24)
    prefix = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="chat_id"\r\n\r\n'
        f'{uid}\r\n--{boundary}\r\n'
        f'Content-Disposition: form-data; name="{key}"; filename="{name}"\r\n'
        f'Content-Type: {mime}\r\n\r\n'
    ).encode()
    body = (prefix, data, f'\r\n--{boundary}--\r\n'.encode())
    return body, {"Content-Type": "multipart/form-data; boundary=" + boundary,
                  "Content-Length": str(sum(map(len, body)))}
