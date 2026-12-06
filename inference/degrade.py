"""Контролируемая деградация: отказ провайдера — режим, а не ошибка.

    check(providers) → {"mode": ok|local_only|cloud_only|none, "alive": {...}}

Живость — дешёвая проба `/v1/models` с таймаутом ~3 с и кэшем на ~20 с:
очередь чата не должна упираться в проверку серверов модели на каждом ходу.
«Жив» здесь значит «отвечает HTTP»: состояние кулдауна после 429/5xx —
дело пула (inference.providers), а не режима.

Режимы:
  ok         — живы оба провайдера, штатный маршрут;
  local_only — облако недоступно: простые запросы идут на локаль, сложные
               получают честный ответ, что облако недоступно (шаг гибрида);
  cloud_only — локаль недоступна: ход уходит в облако, клиент получает
               пометку, что был отказ локального сервера;
  none       — нет ни одного: оркестратор создаёт тикет оператору.
"""
from __future__ import annotations

import time

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore[assignment]

from typing import Any

PROBE_TIMEOUT_S = 3.0
CACHE_TTL_S = 20.0
_CACHE: dict[str, Any] = {"at": 0.0, "result": None}
# ниже TTL — «свежая» проверка; кэш не должен прятать живой отказ в демо
HEALTH_TTL_S = 5.0

NONE_NOTICE = (
    "Сейчас я не могу ответить: сервисы модели временно недоступны. "
    "Обращение передано оператору — он свяжется с вами."
)

NOTICES = {
    "local_only": {
        "complex": (
            "Этот запрос требует облачной модели, а она сейчас недоступна. "
            "Простые вопросы о ваших счетах и картах я отвечу прямо сейчас."
        ),
    },
    "cloud_only": {
        "simple_read": "Локальный сервер модели не ответил — ответ пришёл от облака.",
        "kb": "Локальный сервер модели не ответил — ответ пришёл от облака.",
        "action": "Локальный сервер модели не ответил — действие оформлено облаком.",
        "complex": "Локальный сервер модели не ответил — ответ пришёл от облака.",
    },
}


def _base_url(provider) -> str:
    base = getattr(provider, "base_url", "") or ""
    if not base:
        client = getattr(provider, "client", None)
        inner = getattr(client, "_client", client)
        base = str(getattr(inner, "base_url", "") or "")
    return base.rstrip("/")


def _probe(provider) -> bool:
    """Жив ли сервер модели: /models ответил без транспортной ошибки.

    Ключ здесь не проверяется: 401 от облака — это «сервис жив, токен
    менять не надо», а не «облако упало». Недоступность — только сеть,
    таймаут или 5xx.
    """
    base = _base_url(provider)
    if not base:
        return False
    try:
        with httpx.Client(trust_env=False, timeout=PROBE_TIMEOUT_S) as client:
            status = client.get(f"{base}/models").status_code
        return status < 500
    except Exception:  # noqa: BLE001 — недоступность — результат пробы
        return False


def _probe_all(providers) -> dict[str, bool]:
    alive: dict[str, bool] = {}
    for provider in providers:
        alive[provider.name] = _probe(provider)
    return alive


def check(providers) -> dict:
    """Живы ли провайдеры → режим деградации (кэш на HEALTH_TTL_S секунд)."""
    names = [p.name for p in providers]
    now = time.monotonic()
    cached = _CACHE["result"]
    if cached is not None and cached.get("names") == names and now - _CACHE["at"] < HEALTH_TTL_S:
        return cached["mode"]
    alive = _probe_all(providers)
    local = alive.get("local", False)
    cloud = alive.get("cloud", False)
    if local and cloud:
        mode = "ok"
    elif local:
        mode = "local_only"
    elif cloud:
        mode = "cloud_only"
    else:
        mode = "none"
    result = {"mode": mode, "alive": alive}
    _CACHE.update({"at": now, "result": {"names": names, "mode": result}})
    return result


def notice_for(mode: str, track: str = "") -> str:
    """Текст для клиента: '' — штатный маршрут, молчим."""
    if mode == "ok":
        return ""
    if mode == "none":
        return NONE_NOTICE
    # no default: текста «что-то упало» без последствий для запроса не
    # выдаём — local_only затрагивает только complex, cloud_only — все треки
    return (NOTICES.get(mode) or {}).get(track or "", "")


def clear_cache() -> None:
    """Сброс кэша живости (демо отказов и тесты)."""
    _CACHE.update({"at": 0.0, "result": None})
