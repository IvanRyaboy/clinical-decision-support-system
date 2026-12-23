"""Smoke-тест extraction-агента: thinking отключён, structured output без retry.

Три вызова подряд с одним текстом; для каждого проверяем:
  * результат — валидный FactList (а не проза);
  * agent.run сделал РОВНО один запрос к модели (usage.requests == 1). Если >1 — pydantic-ai
    ушёл в retry, т.е. модель ответила не вызовом output-инструмента (thinking не отключён).

Режимы:
  python scripts/smoke_llm.py          заглушка DeepSeek на localhost, ключ не нужен;
                                       заодно проверяет, что в тело запроса уходит
                                       {"thinking": {"type": "disabled"}}
  python scripts/smoke_llm.py --real   реальный провайдер из .env (нужен DEEPSEEK_API_KEY,
                                       платные вызовы — три коротких запроса)
"""

import argparse
import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402

from services.extraction.app.agent import FactList, build_agent  # noqa: E402
from shared.settings import settings  # noqa: E402

TEXT = "кашель 3 дня, температура 38.5"
CALLS = 3


def make_fake_deepseek(received: list[dict[str, Any]]) -> FastAPI:
    """OpenAI-совместимая заглушка. Ведёт себя как deepseek-flash: с включённым thinking
    отвечает прозой вместо вызова output-инструмента, с выключенным — вызывает его."""
    fake = FastAPI()

    @fake.post("/chat/completions")
    async def chat_completions(request: Request) -> dict[str, Any]:
        body = await request.json()
        received.append(body)
        thinking_off = body.get("thinking") == {"type": "disabled"}
        message: dict[str, Any]
        if thinking_off and body.get("tools"):
            facts = {
                "facts": [
                    {
                        "entity": "кашель",
                        "value": "3 дня",
                        "assertion_status": "present",
                        "evidence_quote": "кашель 3 дня",
                        "confidence": 0.9,
                    }
                ]
            }
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": body["tools"][0]["function"]["name"],
                            "arguments": json.dumps(facts, ensure_ascii=False),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            message = {"role": "assistant", "content": "Пациент жалуется на кашель и температуру."}
            finish = "stop"
        return {
            "id": "chatcmpl-fake",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model", "fake"),
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
        }

    return fake


def start_server(app: FastAPI) -> tuple[uvicorn.Server, int]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    )
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.time() + 10
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("fake DeepSeek did not start")
        time.sleep(0.05)
    return server, port


async def run_calls() -> list[int]:
    requests_made = []
    for i in range(1, CALLS + 1):
        agent = build_agent()
        result = await agent.run(TEXT)
        assert isinstance(result.output, FactList), f"call {i}: not a FactList: {result.output!r}"
        usage = result.usage
        requests_made.append(usage.requests)
        print(
            f"  call {i}: facts={len(result.output.facts)} "
            f"requests={usage.requests} tokens={usage.total_tokens}"
        )
        assert usage.requests == 1, (
            f"call {i}: {usage.requests} запросов к модели — был retry, thinking не отключён"
        )
    return requests_made


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true", help="реальный провайдер из .env")
    args = parser.parse_args()

    received: list[dict[str, Any]] = []
    server = None
    if args.real:
        if not settings.deepseek_api_key:
            print("DEEPSEEK_API_KEY не задан")
            return 2
        print(f"real: {settings.llm_base_url} model={settings.llm_model}")
    else:
        server, port = start_server(make_fake_deepseek(received))
        settings.llm_base_url = f"http://127.0.0.1:{port}"
        settings.deepseek_api_key = "sk-fake"
        print(f"fake DeepSeek on {settings.llm_base_url}")

    try:
        asyncio.run(run_calls())
    except AssertionError as exc:
        print(f"FAILED: {exc}")
        return 1
    finally:
        if server:
            server.should_exit = True

    if not args.real:
        assert len(received) == CALLS, f"HTTP-запросов {len(received)}, ожидалось {CALLS}"
        for body in received:
            assert body["thinking"] == {"type": "disabled"}, body.get("thinking")
            assert body["model"] == settings.llm_model
            assert body["temperature"] == 0.0
        print(f"  request body: thinking={received[0]['thinking']} model={received[0]['model']}")
    print("SMOKE PASSED: structured output без retry")
    return 0


if __name__ == "__main__":
    sys.exit(main())
