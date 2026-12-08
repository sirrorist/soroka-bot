"""Small Bot API client. No token-bearing exceptions escape this boundary."""

import http.client
import json
import logging
import time
import urllib.error
import urllib.request
import uuid

from .diagnostics import action, redact

log = logging.getLogger("sobriety")


class ApiError(Exception):
    def __init__(self, code, retry_after=None, *, method=None, description=None):
        code = code if type(code) is int else None
        retry_after = (
            retry_after if type(retry_after) is int and retry_after > 0 else None
        )
        super().__init__(f"Telegram API error {code}")
        self.code = code
        self.retry_after = retry_after
        self.method = method
        self.description = description

    @property
    def message_not_modified(self):
        return (
            self.code == 400
            and self.method == "editMessageText"
            and isinstance(self.description, str)
            and (
                self.description == "Bad Request: message is not modified"
                or self.description.startswith("Bad Request: message is not modified:")
            )
        )

    @property
    def callback_expired(self):
        return (
            self.code == 400
            and self.method == "answerCallbackQuery"
            and self.description
            == "Bad Request: query is too old and response timeout expired or query ID is invalid"
        )


class NetworkError(Exception):
    pass


class FileTooBig(Exception):
    pass


MAX_UPLOAD = 5 * 1024 * 1024  # a 30 s mp3 is below 1 MB


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Telegram:
    def __init__(self, token):
        self._token = token
        self._opener = urllib.request.build_opener(NoRedirect())

    def call(self, method, fields=None, timeout=15):
        started = time.monotonic()
        try:
            result = self._call(method, fields, timeout)
        except ApiError as exc:
            log.log(
                logging.INFO
                if exc.message_not_modified or exc.callback_expired
                else logging.WARNING,
                "Telegram method=%s action=%s code=%s error=%s retry_after=%s",
                method,
                action.get(),
                exc.code,
                exc.description or "описание отсутствует",
                exc.retry_after,
            )
            raise
        except NetworkError:
            log.warning(
                "Telegram method=%s action=%s: ошибка соединения", method, action.get()
            )
            raise
        log.info(
            "Telegram method=%s: OK (%.0f ms)",
            method,
            (time.monotonic() - started) * 1000,
        )
        return result

    def _call(self, method, fields=None, timeout=15):
        fields = {k: v for k, v in (fields or {}).items() if v is not None}
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/{method}",
            data=json.dumps(fields).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    data = json.load(response)
            except urllib.error.HTTPError as exc:
                with exc:
                    try:
                        data = json.load(exc)
                    except (ValueError, OSError):
                        raise ApiError(exc.code, method=method) from None
        except (OSError, ValueError, http.client.HTTPException):
            raise NetworkError("Telegram connection failed") from None
        if not isinstance(data, dict):
            raise ApiError(None, method=method)
        if data.get("ok") is not True:
            parameters = data.get("parameters") or {}
            retry = (
                parameters.get("retry_after") if isinstance(parameters, dict) else None
            )
            description = data.get("description")
            if isinstance(description, str):
                # Never echo a token, URL or a full reflected outgoing message.
                secret_text = fields.get("text")
                secrets = (
                    self._token,
                    secret_text if isinstance(secret_text, str) else "",
                )
                description = " ".join(redact(description, secrets).split())[:500]
            else:
                description = None
            raise ApiError(
                data.get("error_code"), retry, method=method, description=description
            )
        return data.get("result")

    def download(self, file_id, dest, limit, timeout=30, total=90):
        """Save a Bot API file to `dest`. Raises ApiError/NetworkError, never the token."""
        info = self.call("getFile", {"file_id": file_id})
        path = info.get("file_path") if isinstance(info, dict) else None
        size = info.get("file_size") if isinstance(info, dict) else None
        if not isinstance(path, str) or not path or ".." in path.split("/"):
            raise ApiError(None, method="getFile")
        if type(size) is int and size > limit:
            raise FileTooBig
        request = urllib.request.Request(
            f"https://api.telegram.org/file/bot{self._token}/{path}"
        )
        deadline = time.monotonic() + total
        received = 0
        try:
            with self._opener.open(request, timeout=timeout) as response:
                with open(dest, "wb") as out:
                    while chunk := response.read(65536):
                        received += len(chunk)
                        if received > limit:
                            raise FileTooBig
                        if time.monotonic() > deadline:
                            raise NetworkError("Telegram download timed out")
                        out.write(chunk)
        except (OSError, http.client.HTTPException):
            raise NetworkError("Telegram connection failed") from None
        log.info("Telegram download: OK (%s байт)", received)

    def send_audio(self, chat_id, path, title, timeout=60):
        """sendAudio with a multipart upload of a small local file."""
        boundary = "sb" + uuid.uuid4().hex
        parts = [
            (name, None, str(value).encode())
            for name, value in (("chat_id", chat_id), ("title", title))
        ]
        with open(path, "rb") as source:
            parts.append(("audio", "mix.mp3", source.read(MAX_UPLOAD + 1)))
        if len(parts[-1][2]) > MAX_UPLOAD:
            raise ApiError(None, method="sendAudio")
        body = b""
        for name, filename, data in parts:
            disposition = f'form-data; name="{name}"'
            if filename:
                disposition += f'; filename="{filename}"'
            body += f"--{boundary}\r\nContent-Disposition: {disposition}\r\n".encode()
            if filename:
                body += b"Content-Type: audio/mpeg\r\n"
            body += b"\r\n" + data + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{self._token}/sendAudio",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        try:
            try:
                with self._opener.open(request, timeout=timeout) as response:
                    data = json.load(response)
            except urllib.error.HTTPError as exc:
                with exc:
                    raise ApiError(exc.code, method="sendAudio") from None
        except (OSError, ValueError, http.client.HTTPException):
            raise NetworkError("Telegram connection failed") from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise ApiError(None, method="sendAudio")
