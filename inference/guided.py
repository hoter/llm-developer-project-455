"""Guided decoding: структурированный выход для локальной модели.

Guided применяется там, где запрос готовит контур, а не модель: repair
невалидного плана, классификатор трека. Аргументы tool calls через
OpenAI-API не форсируются — их держат контракты и машинно-читаемые
ошибки (actions/contracts.py).

    guided_chat(messages, schema) → dict
      один вызов локального провайдера с response_format json_schema
      (llama-server, LM Studio, Ollama, vLLM — все умеют); 400 от сервера
      (стек не понял schema) → фолбэк «просто верни JSON» с parse-проверкой.

Стек: явный LLM_LOCAL_STACK или авто-детект по порту (11434 → ollama,
1234 → lmstudio, 8000 → vllm, прочее → llama.cpp).

Проверка: python tests/smoke.py 8. В бою guided использует router
(промпт-режим) и repair планировщика (app/planner.py).
"""
from __future__ import annotations

import json
import os
import re

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore[assignment]

STACK_PORTS = (("11434", "ollama"), ("1234", "lmstudio"), ("8000", "vllm"))
PROBE_MESSAGE = 'Ответь одним словом: "готово"'
SYSTEM_JSON = (
    "Отвечай строго одним JSON-объектом по схеме. Без пояснений, без текста "
    "вне JSON, без markdown.\nСхема {schema}"
)


def _client_config() -> tuple[str, str, str]:
    """(base_url, api_key, stack) локального провайдера из LLM_LOCAL_*."""
    base = os.environ.get("LLM_LOCAL_BASE_URL", "").strip().rstrip("/")
    key = os.environ.get("LLM_LOCAL_API_KEY", "none").strip() or "none"
    stack = os.environ.get("LLM_LOCAL_STACK", "").strip().lower()
    if not stack:
        for port, name in STACK_PORTS:
            if f":{port}" in base:
                stack = name
                break
        else:
            stack = "llama.cpp"
    return base, key, stack


def _loads(content: str) -> dict:
    """Ответ модели → dict: снимает забор ```json, ищет объект в тексте."""
    text = (content or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.MULTILINE).strip()
    try:
        value = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError(f"ответ не JSON: {text[:80]!r}") from None
        try:
            value = json.loads(text[start:end + 1])
        except ValueError:
            raise ValueError(f"ответ не JSON: {text[:80]!r}") from None
    if not isinstance(value, dict):
        raise ValueError(f"ожидался JSON-объект, пришёл {type(value).__name__}")
    return value


def _response_format(schema: dict) -> dict:
    """json_schema, если стек его поддерживает; иначе None (фолбэк «просим JSON»)."""
    stack = _client_config()[2]
    if stack in ("lmstudio", "ollama"):
        # оба знают response_format, но json_schema жёстко ограничивает шаблон
        # сервера: безопаснее общий json_object + схема в промпте
        return {"type": "json_object"}
    return {
        "type": "json_schema",
        "json_schema": {"name": "output", "schema": schema, "strict": False},
    }


def _json_messages(messages: list[dict], schema: dict) -> list[dict]:
    """Ставит «отвечай JSON по схеме» и убирает tools — они не нужны."""
    system = SYSTEM_JSON.format(schema=json.dumps(schema, ensure_ascii=False))
    rest = [m for m in messages if m.get("role") != "system"]
    return [{"role": "system", "content": system}, *rest]


async def _ask(payload: dict, timeout: float = 300.0) -> tuple[str, dict]:
    """Один non-streaming вызов chat/completions → (content, usage).

    Слой берётся из пула (как и у агентов): thinking выключается там же,
    где у всех остальных вызовов контура, а окно хода видно здесь.
    """
    from inference.providers import PROVIDERS, _extra_body

    base, key, _ = _client_config()
    if not base:
        raise RuntimeError("LLM_LOCAL_BASE_URL не задан — guided некуда слать запрос")
    body = dict(payload)
    if body.get("response_format") is None:
        body.pop("response_format", None)
    local = next((p for p in PROVIDERS if p.name == "local"), None)
    if local is not None:
        extra = _extra_body("local")
        if _plan_ctx(body.get("messages", [])):
            # repair плана — второй шанс, а не второй полный «разум»: думать
            # над выбором агента по сообщению клиента незачем
            extra["chat_template_kwargs"] = {**dict(extra.get("chat_template_kwargs") or {}),
                                             "enable_thinking": False}
        for name, value in extra.items():
            body.setdefault(name, value)
    if body.get("max_tokens"):
        body["max_tokens"] = max(int(body["max_tokens"]), 1024)
    if _plan_ctx(body.get("messages", [])):
        # схема Plan большая: много шагов со своими полями; 1024 обрезает
        # JSON на середине, и ответ приходит невалидным
        body["max_tokens"] = max(int(body.get("max_tokens") or 0),
                                 int(os.environ.get("LLM_GUIDED_PLAN_TOKENS", "2560")))
    async with httpx.AsyncClient(trust_env=False, timeout=timeout) as client:
        r = await client.post(
            f"{base}/chat/completions",
            json=body,
            headers={"Authorization": f"Bearer {key}"},
        )
        if r.status_code >= 400:
            raise _HttpError(r.status_code, r.text[:300])
        data = r.json()
    return data["choices"][0]["message"].get("content") or "", data.get("usage") or {}


def _plan_ctx(messages: list[dict]) -> bool:
    """Это запрос плана (а не классификатора)? Схема Plan называет себя."""
    return "Схема {" in " ".join(str(m.get("content") or "") for m in messages or [])


class _HttpError(Exception):
    def __init__(self, status: int, text: str) -> None:
        self.status = status
        self.text = text
        super().__init__(f"HTTP {status}: {text}")


async def guided_chat(messages: list[dict], schema: dict, *, with_usage: bool = False) -> dict | tuple[dict, object]:
    """Ответ модели строго по схеме; невалидный текст — ещё один запрос с ошибкой.

    with_usage=True — вернуть (dict, Usage) для SDK-модели: вызов тоже идёт
    «мимо» Runner, и расчёт стоимости сценария должен его видеть.
    """
    base, _, _ = _client_config()
    model = os.environ.get("LLM_LOCAL_MODEL", "").strip()
    if not model:
        raise RuntimeError("LLM_LOCAL_MODEL не задан — guided не знает, какую модель звать")
    chat = _json_messages(messages, schema)
    payload = {
        "model": model,
        "messages": chat,
        "temperature": 0,
        "max_tokens": int(os.environ.get("LLM_GUIDED_MAX_TOKENS", "1024")),
        "response_format": _response_format(schema),
    }
    usage: dict = {}
    try:
        content, usage = await _ask(payload)
        result = _loads(content)
        return (result, _usage_of(usage, with_usage)) if with_usage else result
    except _HttpError as e:
        if e.status != 400:
            raise
    except ValueError:
        pass
    # фолбэк: стек не понял schema (400) или JSON не собрался — просим JSON
    # словами и повторяем один раз с текстом ошибки
    repair = [
        *messages,
        {"role": "user", "content": "Твой ответ не разобрался как JSON. Верни только JSON-объект "
                                    f"по схеме, без текста вокруг. Схема: "
                                    f"{json.dumps(schema, ensure_ascii=False)}"},
    ]
    payload["messages"] = _json_messages(repair, schema)
    payload.pop("response_format", None)
    content, usage = await _ask(payload)
    result = _loads(content)
    return (result, _usage_of(usage, True)) if with_usage else result


def _usage_of(raw: dict, with_usage: bool):
    if not with_usage:
        return None
    from agents.usage import Usage

    return Usage(requests=1, input_tokens=int(raw.get("prompt_tokens") or 0),
                 output_tokens=int(raw.get("completion_tokens") or 0),
                 total_tokens=int(raw.get("total_tokens") or 0))
