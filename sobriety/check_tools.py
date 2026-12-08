"""Check whether the router model supports function calling (run on the server).

Usage inside the sobriety container (the key stays in its environment):
    docker compose --profile sobriety exec sobriety python -m sobriety.check_tools
Prints only a verdict; never the key, address, request or answer.
"""

import sys
import threading

from sobriety.llm import LLMConfig, RouterError, stream
from sobriety.tools import ToolCall

TOY = [
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": "Weather in a city.",
            "parameters": {
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            },
        },
    }
]


def main():
    try:
        config = LLMConfig.from_env()
    except ValueError:
        print("ОШИБКА: переменные SOBRIETY_LLM_* заданы неверно")
        return 2
    if not config:
        print("ОШИБКА: SOBRIETY_LLM_* не заданы в окружении")
        return 2
    messages = [
        {
            "role": "user",
            "content": "Какая сейчас погода в Казани? Используй инструмент.",
        }
    ]
    try:
        calls = [
            piece
            for piece in stream(config, messages, threading.Event(), tools=TOY)
            if isinstance(piece, ToolCall)
        ]
    except RouterError as exc:
        print(
            f"НЕТ: роутер отклонил запрос с tools (HTTP {exc.code}); поиск отключится сам"
        )
        return 1
    if calls and calls[0].name == "get_weather":
        print("ДА: модель вызывает инструменты (стриминг), поиск будет работать")
        return 0
    print("НЕТ: модель ответила текстом без вызова; поиск не сработает")
    return 1


if __name__ == "__main__":
    sys.exit(main())
