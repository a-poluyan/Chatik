"""Клиент Telegram Bot API без сторонних библиотек."""

import json
import re
import secrets
import time
from http.client import HTTPSConnection

DOWNLOAD_MB, UPLOAD_MB = 20, 50
DOWNLOAD_LIMIT = DOWNLOAD_MB * 1024 * 1024
UPLOAD_LIMIT = UPLOAD_MB * 1024 * 1024

# Пробелы, пустые строки и маркеры списков остаются текстом.
MARKUP = re.compile(
    r"^(?P<fence>```|~~~)(?P<language>[\w+.-]*)[ \t]*\r?\n(?P<pre>[\s\S]*?)\r?\n(?P=fence)[ \t]*(?=\r?$)"
    r"|^#{1,6}[ \t](?P<heading>[^\r\n]+)"
    r"|^>[ \t](?P<blockquote>[^\r\n]+)"
    r"|`(?P<code>[^`\r\n]+)`"
    r"|(?<!!)\[(?P<label>[^\[\]\r\n]+)\]\((?P<url>https?://[^\s()]+(?:\([^\s()]*\)[^\s()]*)*)\)"
    r"|(?P<literal>https?://[^\s<>]+|^[*_]{3,}(?=[ \t]*\r?$))"
    r"|(?<![\w*\\])(?P<strong>\*\*|\\\*\\\*|__)(?=\S)(?P<bold>[^\r\n]+?)(?<!\s)(?P=strong)(?![\w*_])"
    r"|(?<![\w*\\])(?P<em>[*_])(?=[^\s*_])(?P<italic>[^\r\n]+?)(?<!\s)(?P=em)(?![\w*_])"
    r"|~~(?=\S)(?P<strikethrough>[^\r\n]+?)(?<!\s)~~",
    re.MULTILINE,
)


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
        def post(part, marks=None):
            fields = {"entities": marks} if marks else {}
            if trace is not None:
                attempt = {"method": "sendMessage", "sent": part, **diagnostic_text(fields)}
                trace.append(attempt)
            try:
                result = self.call("sendMessage", chat_id=uid, text=part,
                                   link_preview_options={"is_disabled": True}, **fields)
            except Exception as exc:
                if trace is not None:
                    attempt["error"] = exc.status if isinstance(exc, TelegramError) else type(exc).__name__
                raise
            if trace is not None:
                attempt["telegram"] = diagnostic_text(result)

        text, entities = reply_entities(text) if markdown else (text, [])
        base = 0
        for start in range(0, len(text), 4000):
            part = text[start:start + 4000]
            end = base + utf16_len(part)
            marks = []
            for entity in entities:
                left = max(base, entity["offset"])
                right = min(end, entity["offset"] + entity["length"])
                if left < right:
                    marks.append(dict(entity, offset=left - base, length=right - left))
            base = end
            if not part.strip():
                continue
            try:
                post(part, marks)
            except TelegramError as exc:
                # Только явный отказ. После сетевого сбоя сообщение уже могло дойти.
                if exc.status != 400 or not marks:
                    raise
                post(part)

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


def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def reply_entities(text):
    """Снять разметку, считая позиции Telegram по уже видимому тексту."""
    parts, entities = [], []
    offset = 0

    def append(value):
        nonlocal offset
        parts.append(value)
        offset += utf16_len(value)

    def render(source, depth=0):
        pos = 0
        for match in MARKUP.finditer(source):
            append(source[pos:match.start()])
            pos = match.end()
            kind = match.lastgroup
            value = match[kind]
            if kind == "literal":
                append(value)
                continue
            extra = {}
            if kind == "heading":
                kind = "bold"
            elif kind == "url":
                extra["url"] = value
                kind, value = "text_link", match["label"]
            elif kind == "pre" and match["language"]:
                extra["language"] = match["language"]

            start, first = offset, len(entities)
            # ponytail: разбираем обычную вложенность, глубокую разметку оставляем текстом.
            if kind in ("code", "pre") or depth >= 3:
                append(value)
            else:
                render(value, depth + 1)
            # Не оборачиваем код в стили и не дублируем их во вложенном тексте.
            if offset > start and not any(e["type"] in (kind, "code", "pre") for e in entities[first:]):
                entities.append(dict(type=kind, offset=start, length=offset - start, **extra))
        append(source[pos:])

    render(text)
    entities.sort(key=lambda e: (e["offset"], -e["length"]))
    return "".join(parts), entities


def diagnostic_text(result):
    """Только текст и разметка, без адресатов и метаданных профиля."""
    data = {"text": result["text"]} if "text" in result else {}
    if "entities" in result:
        data["entities"] = [{k: e[k] for k in ("type", "offset", "length", "language") if k in e}
                            for e in result["entities"]]
    return data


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
