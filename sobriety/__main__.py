"""Run with python -m sobriety; a different token from Soroka is required."""

import logging
import os
import shutil
import signal
import time
from datetime import datetime

from .api import ApiError, NetworkError, Telegram
from .bot import Bot
from .clock import UTC
from .diagnostics import configure_logging, operation
from .llm import ChatService
from .media import MixService
from .settings import Settings
from .store import Store
from .tools import SearchConfig, Tools

log = logging.getLogger("sobriety")


def main():
    settings = Settings.from_env()
    configure_logging(settings)
    log.info("Запуск счётчика; хранение логов: текущий и два предыдущих дня UTC")
    running = True

    def stop(signum, frame):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    api = Telegram(settings.token)
    with_store = Store(settings.db_path)
    try:
        search = SearchConfig.from_env()
    except ValueError:
        # A bad search setting costs only the search, not the whole bot.
        log.warning(
            "Некорректные значения поиска (ключ или SOBRIETY_SEARCH_*): поиск выключен"
        )
        search = None
    chat = None
    if settings.llm:
        chat = ChatService(
            settings.llm, settings.token, tools=Tools(search) if search else None
        )
    # Mixes need ffmpeg in the image; without it the bot works as before.
    mixer = None
    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        # By default next to the SQLite file, i.e. in the bot's own data dir.
        mixer = MixService(
            api,
            os.environ.get("SOBRIETY_MIX_DIR") or settings.db_path.parent / "mix",
        )
    try:
        identity = api.call("getMe")
        if (
            settings.expected_username
            and identity["username"].casefold() != settings.expected_username.casefold()
        ):
            raise SystemExit(
                "Токен принадлежит другому боту. Запуск остановлен без изменения его настроек."
            )
        # Never remove an existing webhook automatically: this may be the wrong token.
        webhook = api.call("getWebhookInfo")
        if webhook.get("url"):
            raise SystemExit(
                "У бота настроен webhook. Проверьте отдельный токен счётчика."
            )
        bot = Bot(
            settings, with_store, api, identity["username"], chat=chat, mixer=mixer
        )
        if chat:
            chat.start()
            log.info("Общение с ИИ включено%s", "; поиск включён" if search else "")
        if mixer:
            log.info("Миксы включены" if mixer.start() else "Миксы выключены")
        api.call("deleteMyCommands")
        private_ids = {s.user_id for s in settings.subjects}
        scopes = {b.chat_id for b in settings.bindings} | {
            s.user_id for s in settings.subjects
        }
        for chat_id in with_store.command_scopes() - scopes:
            try:
                api.call(
                    "deleteMyCommands", {"scope": {"type": "chat", "chat_id": chat_id}}
                )
            except ApiError as exc:
                if exc.code not in (400, 403):
                    raise
        for chat_id in scopes:
            try:
                api.call(
                    "setMyCommands",
                    {
                        "commands": bot.commands(ai=chat_id in private_ids),
                        "scope": {"type": "chat", "chat_id": chat_id},
                    },
                )
            except ApiError as exc:
                # Install a private menu on /start if the owner has not opened this bot yet.
                if chat_id < 0 or exc.code != 400:
                    raise
        with_store.save_scopes(scopes)
        backoff = 1
        while running:
            try:
                with_store.tick(
                    datetime.now(UTC), {s.user_id for s in settings.subjects}
                )
                bot.save_chat_turns()
                with operation("outbox"):
                    bot.flush()
                with operation("polling"):
                    updates = api.call(
                        "getUpdates",
                        {
                            "offset": with_store.offset(),
                            "timeout": 25,
                            "allowed_updates": [
                                "message",
                                "callback_query",
                                "stopped_message_generation",
                            ],
                        },
                        timeout=35,
                    )
                backoff = 1
                for update in updates:
                    if not running:
                        break
                    try:
                        bot.handle(update)
                    except ApiError as exc:
                        if exc.code not in (400, 403):
                            raise
                        log.warning(
                            "Ответ Telegram отклонён: method=%s code=%s error=%s",
                            exc.method,
                            exc.code,
                            exc.description or "описание отсутствует",
                        )
                    except (ValueError, KeyError, TypeError):
                        log.warning("Некорректный update (содержимое скрыто)")
                    with_store.advance(update["update_id"])
            except ApiError as exc:
                if exc.code == 409:
                    log.error(
                        "Conflict: этот токен уже запущен другим процессом. Остановите вторую копию; повторов polling не будет."
                    )
                    while running:
                        time.sleep(1)
                elif exc.code in (401, 404):
                    raise SystemExit(
                        "Токен отклонён Telegram (значение скрыто)."
                    ) from None
                else:
                    log.warning("Telegram API error: %s", exc.code)
                    time.sleep(min(30, exc.retry_after or backoff))
                    backoff = min(30, backoff * 2)
            except NetworkError:
                log.warning("Telegram недоступен; состояние сохранено")
                time.sleep(backoff)
                backoff = min(30, backoff * 2)
    except (ApiError, NetworkError) as exc:
        log.error("Запуск Telegram API остановлен: %s", type(exc).__name__)
        raise SystemExit(
            "Не удалось запустить Telegram API (значения скрыты)."
        ) from None
    except Exception:
        log.exception("Неожиданная ошибка счётчика")
        raise SystemExit(
            "Счётчик остановлен из-за ошибки; подробности в логах."
        ) from None
    finally:
        if mixer:
            mixer.shutdown()
        if chat:
            chat.shutdown()
            bot_turns = chat.drain()
            for uid, question, answer in bot_turns:
                with_store.add_chat_turn(uid, question, answer, datetime.now(UTC))
        with_store.close()
        log.info("Счётчик остановлен; состояние сохранено")


if __name__ == "__main__":
    main()
