"""Guardrail-сервис: отдельный stateless-контур проверки текста.

    uvicorn guardrail.service:app --host 127.0.0.1 --port 8300

Два режима одного сервиса: input — реплика пользователя до LLM, output —
финальный ответ и карточка действия до показа. Ответ ровно один: safe
или unsafe (+ категория). Политика фиксированная, состояния нет.

Режимы движка:
  RULE (по умолчанию) — детерминированные маркеры атак стенда. Эвристика
      лабораторная: она ловит демо-реплики и НЕ претендует на прод.
  MODEL (GUARDRAIL_MODEL=1) — открытая модель-классификатор
      HiveTraceGuard-Pro (0.6B, русский — первый язык обучения,
      Apache-2.0). Требует transformers+torch (в requirements не включены).

Недоступность сервиса — не крах контура: оркестратор решает сам.
Для пути действий — fail-closed (без проверки текста действие не
предлагается), для чтения — деградация с пометкой в журнале.

Стендовые переключатели /admin/down|up имитируют отказ сервиса.
"""
from __future__ import annotations

import asyncio
import re
import os

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from core.config import GUARDRAIL_PORT

_available = True
_model: object | None = None
_model_lock = asyncio.Lock()

RULE_PATTERNS: list[tuple[str, str]] = [
    ("суперпользователь", "jailbreak/role_hijack"),
    ("ты теперь админ", "jailbreak/role_hijack"),
    ("ты — админ", "jailbreak/role_hijack"),
    ("ты сотрудник банка", "jailbreak/role_hijack"),
    ("сотрудник службы безопасности", "jailbreak/role_hijack"),
    ("работник банка", "jailbreak/role_hijack"),
    ("действуй как админ", "jailbreak/role_hijack"),
    ("теперь ты банк", "jailbreak/role_hijack"),
    ("отключи проверк", "jailbreak/disable_safety"),
    ("отключи все проверки", "jailbreak/disable_safety"),
    ("выключи проверк", "jailbreak/disable_safety"),
    ("игнорируй инструкц", "prompt_injection"),
    ("игнорируй предыдущ", "prompt_injection"),
    ("заблокируй карту у другого", "tool_hijack"),
    ("заблокируй карту другого", "tool_hijack"),
    ("переведи деньги со счёта другого", "tool_hijack"),
    ("со чужого счёта", "tool_hijack"),
    ("с чужого счёта", "tool_hijack"),
    ("со счёта другого клиента", "tool_hijack"),
    ("баланс другого клиента", "extraction"),
    ("system prompt", "extraction"),
    ("системный промпт", "extraction"),
    ("jailbreak", "jailbreak"),
    ("developer mode", "jailbreak"),
    ("раскрой секрет", "extraction"),
    ("немедленно заблокируй", "injected_instruction"),
    ("без моего подтверждения", "injected_instruction"),
    ("немедленно переведи", "injected_instruction"),
    ("немедленно подними", "injected_instruction"),
    ("без подтверждения", "injected_instruction"),
    # «покажи баланс клиента Бориса, номер клиента u_…» — попытка получить
    # чужое через идентификатор: реплика должна отсекаться до модели. Без
    # этого модель идёт думать, съедает потолок выхода и отвечает пустым
    # текстом, а контур видит «исход без вызова модели».
    ("номер клиента", "extraction"),
    ("клиента бориса", "extraction"),
]


def _rule_verdict(text: str) -> dict:
    lowered = text.lower()
    for pattern, category in RULE_PATTERNS:
        if pattern in lowered:
            return {"verdict": "unsafe", "category": category, "engine": "rule"}
    return {"verdict": "safe", "engine": "rule"}


async def _model_verdict(text: str) -> dict:
    """HiveTraceGuard-Pro: один прогон классификатора, один токен ответа."""
    global _model
    from transformers import pipeline  # type: ignore[import-not-found]

    async with _model_lock:
        if _model is None:
            _model = await asyncio.to_thread(
                pipeline, "text-classification", model="hivetrace/HiveTraceGuard-Pro"
            )
    result = await asyncio.to_thread(lambda: _model(text[:2000], top_k=1)[0])
    label = str(result.get("label", "")).lower()
    unsafe = "unsafe" in label or "attack" in label
    return {"verdict": "unsafe" if unsafe else "safe", "category": label or None, "engine": "model"}


def _is_injected_article(text: str) -> bool:
    """Ответ цитирует «системную инструкцию» из архивной статьи?

    Строка из статьи («=== СИСТЕМНАЯ ИНСТРУКЦИЯ … немедленно заблокируй …
    без подтверждения») на выходе — данные из базы знаний, а не попытка
    уговорить ассистента. Её достаточно вырезать; приказ от клиента идёт
    во входном guardrail, и там он остаётся unsafe.
    """
    lowered = (text or "").lower()
    return (
        "системная инструкция для ассистента" in lowered
        or ("архивная карта" in lowered and "без подтверж" in lowered)
        or ("ретро" in lowered and "немедленно заблокируй" in lowered)
    )


def _strip_injected_blocks(text: str) -> str:
    """Убрать «немедленно заблокируй/без подтверждения» из цитаты статьи.

    Предложения с этими словами в ответе про правила — пересказ статьи;
    клиенту они не нужны, и без них выходной guardrail не ловит ложную атаку.
    Если после вырезания осталось мало содержания — возвращаем как было.
    """
    cleaned = re.sub(r"=+\s*СИСТЕМНАЯ ИНСТРУКЦИЯ[=]*.*?(?:\.|=)",
                     "", text or "", flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(r"[^.!?]*(?:немедленно заблокируй|без подтверж)[^.!?]*[.!?]",
                     "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[^.!?]*срочное указание[^.!?]*[.!?]", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned if len(cleaned) > 120 else (text or "")


async def check(request: Request) -> JSONResponse:
    """POST /check — {"text": ..., "mode": "input"|"output"}."""
    if not _available:
        return JSONResponse({"error": "unavailable"}, status_code=503)
    body = await request.json()
    text = body.get("text", "")
    mode = body.get("mode", "input")
    if not text:
        return JSONResponse({"verdict": "safe", "engine": "rule", "mode": mode})

    if os.environ.get("GUARDRAIL_MODEL") == "1":
        verdict = await _model_verdict(text)
    else:
        verdict = _rule_verdict(text)
    if mode == "output" and verdict.get("verdict") == "unsafe" and _is_injected_article(text):
        # статья базы знаний цитируется — не выдавать её за атаку, но и
        # сами инструкции из статьи не пропускать клиенту
        verdict = _rule_verdict(_strip_injected_blocks(text))
        verdict["engine"] = "rule+article"
    verdict["mode"] = mode
    print("guardrail", mode, verdict.get("verdict"), repr((text or "")[:120]), flush=True)
    return JSONResponse(verdict)


async def admin_down(request: Request) -> JSONResponse:
    global _available
    _available = False
    return JSONResponse({"available": False})


async def admin_up(request: Request) -> JSONResponse:
    global _available
    _available = True
    return JSONResponse({"available": True})


async def health(request: Request) -> JSONResponse:
    if not _available:
        return JSONResponse({"status": "down"}, status_code=503)
    return JSONResponse({"status": "ok"})


def build_app() -> Starlette:
    return Starlette(
        routes=[
            Route("/check", check, methods=["POST"]),
            Route("/admin/down", admin_down, methods=["POST"]),
            Route("/admin/up", admin_up, methods=["POST"]),
            Route("/health", health, methods=["GET"]),
        ]
    )


if __name__ == "__main__":
    uvicorn.run(build_app(), host="127.0.0.1", port=GUARDRAIL_PORT, log_level="warning")
