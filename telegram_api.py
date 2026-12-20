"""Клиент Telegram Bot API без сторонних библиотек."""

import json
import re
import secrets
import time
from http.client import HTTPSConnection

DOWNLOAD_MB, UPLOAD_MB = 20, 50
DOWNLOAD_LIMIT = DOWNLOAD_MB * 1024 * 1024
UPLOAD_LIMIT = UPLOAD_MB * 1024 * 1024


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

    def send(self, uid, text):
        for start in range(0, len(text), 4000):
            part = text[start:start + 4000]
            if part.strip():
                self.call("sendMessage", chat_id=uid, text=part, link_preview_options={"is_disabled": True})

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
