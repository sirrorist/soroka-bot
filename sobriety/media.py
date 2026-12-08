"""Receiving two audio/video files and mixing them, one job at a time.

Files live in a private directory under the work dir and are removed after
every job, on errors and when a waiting pair expires. Nothing about the files
(names, captions, contents) is logged.
"""

import logging
import queue
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .api import ApiError, FileTooBig, NetworkError
from .mixer import MODES, MixError, make_mix

log = logging.getLogger("sobriety")

MAX_FILE = 20 * 1024 * 1024  # Bot API getFile limit
PENDING_TTL = 600  # seconds a first track waits for the second
QUEUE_SIZE = 3
TITLE = "Микс от Собра"
MODE_BUTTONS = (("Склейка", "concat"), ("Наложение", "overlay"))


def extract(message):
    """(file_id, size) of an audio-like attachment, or None."""
    for key in ("audio", "voice", "video", "video_note"):
        item = message.get(key)
        if isinstance(item, dict) and isinstance(item.get("file_id"), str):
            return item["file_id"], item.get("file_size")
    item = message.get("document")
    if isinstance(item, dict) and isinstance(item.get("file_id"), str):
        mime = item.get("mime_type")
        if isinstance(mime, str) and mime.startswith(("audio/", "video/")):
            return item["file_id"], item.get("file_size")
    return None


@dataclass
class Pending:
    dir: Path
    stamp: float
    files: list = field(default_factory=list)


@dataclass(frozen=True)
class Task:
    kind: str  # "ingest" or "mix"
    user_id: int
    chat_id: int
    file_id: str = ""
    mode: str = ""


class MixService:
    def __init__(self, api, workdir, mixer=make_mix, clock=time.monotonic):
        self.api = api
        self.workdir = Path(workdir)
        self.mixer = mixer
        self.clock = clock
        self.jobs = queue.Queue(maxsize=QUEUE_SIZE)
        self.lock = threading.Lock()
        self.pending = {}  # user_id -> Pending
        self.busy = set()  # users with a queued or running task
        self.thread = None
        self.enabled = False

    def start(self):
        """Prepare the work dir. False (mixes off) when it cannot be made."""
        try:
            self.workdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            # A crash may leave our own mix-* dirs; anything else in a shared
            # directory is not ours and stays.
            for leftover in self.workdir.glob("mix-*"):
                if leftover.is_dir() and not leftover.is_symlink():
                    shutil.rmtree(leftover, ignore_errors=True)
        except OSError:
            log.warning("Микс: рабочий каталог недоступен, миксы выключены")
            return False
        self.enabled = True
        self.thread = threading.Thread(target=self._work, name="mix", daemon=True)
        self.thread.start()
        return True

    def shutdown(self):
        try:
            self.jobs.put_nowait(None)
        except queue.Full:
            pass
        if self.thread:
            self.thread.join(timeout=5)
        with self.lock:
            for user_id in list(self.pending):
                self._drop(user_id)

    def _submit(self, task):
        with self.lock:
            if task.user_id in self.busy:
                return "busy"
            try:
                self.jobs.put_nowait(task)
            except queue.Full:
                return "full"
            self.busy.add(task.user_id)
        return "ok"

    def accept(self, user_id, chat_id, file_id, size):
        """Queue a received file. Returns 'off', 'toobig', 'busy', 'full' or 'ok'."""
        if not self.enabled:
            return "off"
        if type(size) is int and size > MAX_FILE:
            return "toobig"
        return self._submit(Task("ingest", user_id, chat_id, file_id))

    def choose(self, user_id, chat_id, mode):
        """Start the mix of two waiting files: 'off', 'none', 'busy', 'full', 'ok'."""
        if not self.enabled:
            return "off"
        with self.lock:
            ready = self.pending.get(user_id)
            if mode not in MODES or not ready or len(ready.files) != 2:
                return "none"
        return self._submit(Task("mix", user_id, chat_id, mode=mode))

    def _drop(self, user_id):
        entry = self.pending.pop(user_id, None)
        if entry:
            shutil.rmtree(entry.dir, ignore_errors=True)

    def _say(self, chat_id, text, markup=None):
        try:
            self.api.call(
                "sendMessage",
                {"chat_id": chat_id, "text": text, "reply_markup": markup},
            )
        except (ApiError, NetworkError):
            log.warning("Микс: сообщение не отправлено")

    def _expire(self):
        now = self.clock()
        with self.lock:
            for user_id, entry in list(self.pending.items()):
                if user_id not in self.busy and now - entry.stamp > PENDING_TTL:
                    self._drop(user_id)

    def _work(self):
        while True:
            try:
                task = self.jobs.get(timeout=60)
            except queue.Empty:
                self._expire()
                continue
            if task is None:
                return
            try:
                self._expire()
                if task.kind == "ingest":
                    self._ingest(task)
                else:
                    self._mix(task)
            except Exception:
                log.exception("Микс: неожиданная ошибка")
                with self.lock:
                    self._drop(task.user_id)
            finally:
                with self.lock:
                    self.busy.discard(task.user_id)

    def _ingest(self, task):
        with self.lock:
            entry = self.pending.get(task.user_id)
            if entry and len(entry.files) >= 2:
                self._drop(task.user_id)  # a third file starts over
                entry = None
            if not entry:
                entry = Pending(
                    Path(tempfile.mkdtemp(prefix="mix-", dir=self.workdir)),
                    self.clock(),
                )
                self.pending[task.user_id] = entry
        dest = entry.dir / f"in{len(entry.files)}.bin"
        try:
            self.api.download(task.file_id, dest, MAX_FILE)
        except FileTooBig:
            self._ingest_failed(task, entry, "Файл больше 20 МБ. Пришлите поменьше.")
            return
        except (ApiError, NetworkError, OSError):
            log.warning("Микс: файл не скачан")
            self._ingest_failed(
                task, entry, "Не удалось получить файл. Пришлите ещё раз."
            )
            return
        with self.lock:
            entry.files.append(dest)
            entry.stamp = self.clock()
            count = len(entry.files)
        if count == 1:
            self._say(
                task.chat_id,
                "Первый трек принят. Пришлите второй, потом выберете склейку или наложение. "
                "Для наложения первым должна быть музыка, вторым - то, что накладываем.",
            )
            return
        rows = [
            [
                {"text": name, "callback_data": f"sb:mix:{task.user_id}:{mode}"}
                for name, mode in MODE_BUTTONS
            ]
        ]
        self._say(
            task.chat_id,
            "Оба трека у меня. Склейка - плавный переход из первого во второй, "
            "наложение - второй тихо поверх первого. Итог 15-30 секунд.",
            {"inline_keyboard": rows},
        )

    def _ingest_failed(self, task, entry, text):
        with self.lock:
            if not entry.files:
                self._drop(task.user_id)
        self._say(task.chat_id, text)

    def _mix(self, task):
        with self.lock:
            entry = self.pending.pop(task.user_id, None)
        if not entry or len(entry.files) != 2:
            if entry:
                shutil.rmtree(entry.dir, ignore_errors=True)
            return
        try:
            self._say(task.chat_id, "Собираю микс, это около минуты.")
            out = entry.dir / "out.mp3"
            try:
                self.mixer(task.mode, entry.files[0], entry.files[1], out)
                self.api.send_audio(task.chat_id, out, TITLE)
            except MixError as exc:
                self._say(task.chat_id, str(exc))
            except (ApiError, NetworkError, OSError):
                log.warning("Микс: результат не отправлен")
                self._say(
                    task.chat_id, "Не удалось отправить результат. Попробуйте ещё раз."
                )
            else:
                log.info("Микс: готово, режим %s", task.mode)
        finally:
            shutil.rmtree(entry.dir, ignore_errors=True)
