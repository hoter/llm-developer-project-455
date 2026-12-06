"""Пул провайдеров модели: облако и локаль под одним контрактом.

    # .env: порядок пула и параметры каждого провайдера
    LLM_PROVIDER_ORDER=cloud,local
    LLM_CLOUD_BASE_URL=...   LLM_CLOUD_MODEL=...   LLM_CLOUD_API_KEY=...
    LLM_LOCAL_BASE_URL=...   LLM_LOCAL_MODEL=...   LLM_LOCAL_STACK=llama.cpp

Пул собирается по LLM_PROVIDER_ORDER: первый живой — основной, остальные —
fallback. Ход живёт на одной модели (sticky по trace_id): планировщик,
доменные агенты и редактор одного хода не расползаются по провайдерам,
иначе рассуждение одного агента окажется несовместимым с ответом другого.

Ретраи только на сбоях транспорта и перегрузке: 429 / 5xx / таймаут /
сетевая ошибка отправляют вызов следующему провайдеру, источник уходит в
кулдаун. 400 / 401 / 403 — ошибка самого вызова (схема, ключ, права): другой
провайдер её не исправит, вызов падает как есть.
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
)

try:  # openai >= 2: «не передавать поле» — это сентинел Omit, а не None
    from openai import Omit
except ImportError:  # pragma: no cover — старые версии SDK
    Omit = type("Omit", (), {})

ROOT = Path(__file__).resolve().parent.parent
log = logging.getLogger(__name__)

TAIL_TIMEOUT_S = 180
DEFAULT_COOLDOWN_S = 60
# SDK по умолчанию обрывает агента после 10 кругов план→инструмент→ответ.
# Малая модель с потолком на «размышление» делает кругов больше (пустой
# вызов, повтор после ошибки контракта), и ход зря уходил в деградацию.
DEFAULT_MAX_TURNS = 24

PROVIDERS: list[Provider] = []
TRACE_PROVIDERS: dict[str, str] = {}


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _chat_client(base_url: str, api_key: str, *, timeout_s: float):
    """httpx-клиент для chat/completions.

    Соединение даёт 10 с, чтение — длинное: локальному серверу первый токен
    может идти минутами (prompt eval на CPU), и зажатый read-таймаут рвал бы
    рабочий вызов. Обрыв на этом участке ушёл бы в failover, хотя сервер жив.
    """
    return httpx.AsyncClient(
        trust_env=False,
        timeout=httpx.Timeout(10.0, connect=10.0, read=timeout_s, write=10.0, pool=10.0),
    )


def _env_str(key: str, default: str = "") -> str:
    """Переменная окружения или строка .env (--env-file uvicorn их не кладёт в environ)."""
    value = os.environ.get(key)
    if value is None or value == "":
        try:
            from core import config

            value = getattr(config, "env_file", {}).get(key, default)
        except Exception:  # noqa: BLE001 — без config остаётся default
            value = default
    return str(value if value is not None else default).strip()


def _extra_body(provider_name: str) -> dict:
    """Параметры вызова, которые не входят в стандартное тело chat/completions."""
    limit = _int_env("LLM_MAX_TOKENS", 0)
    extra: dict = {"max_tokens": limit} if limit > 0 else {}
    if provider_name == "local":
        # n_ctx приходит отдельным полем или не приходит вовсе — ollama так
        # ждёт num_ctx (иначе 400 на лишнее поле). llama-server и LM Studio
        # держат окно на сервере: численное ограничение — LLM_MAX_TOKENS,
        # а долгий ход переживает ротацию контекста (LLM_LOCAL_KV_POLICY).
        if _local_stack() == "ollama":
            ctx = _int_env("LLM_LOCAL_CTX", 0)
            if ctx > 0:
                extra["n_ctx"] = ctx
        chat_template = _local_chat_template_kwargs()
        if chat_template:
            extra["chat_template_kwargs"] = chat_template
    return extra


def _local_stack() -> str:
    """Стек локального сервера: явный LLM_LOCAL_STACK или авто-детект по порту."""
    stack = _env_str("LLM_LOCAL_STACK", "").lower()
    if stack:
        return stack
    url = _env_str("LLM_LOCAL_BASE_URL", "")
    for port, name in (("11434", "ollama"), ("1234", "lmstudio"), ("8000", "vllm")):
        if f":{port}" in url:
            return name
    return "llama.cpp"

def _local_chat_template_kwargs() -> dict:
    """LLM_LOCAL_CHAT_KWARGS (JSON) → chat_template_kwargs для llama-server.

    Qwen3 по умолчанию думает: на CPU это десятки секунд до первого токена
    и длинные ответы. {enable_thinking: false} отключает разум на уровне
    шаблона чата — на всех вызовах контура сразу.
    """
    raw = _env_str("LLM_LOCAL_CHAT_KWARGS", "")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        log.warning("LLM_LOCAL_CHAT_KWARGS: не JSON — игнорирую")
        return {}
    return value if isinstance(value, dict) else {}



@dataclass
class Provider:
    name: str
    model: str
    client: Any
    cooldown_until: float = 0.0
    base_url: str = ""
    stack: str = ""
    timeout_s: float = TAIL_TIMEOUT_S
    last_error: str = field(default="")

    def live(self, now: float | None = None) -> bool:
        return (now if now is not None else time.monotonic()) >= self.cooldown_until

    def cool_down(self, seconds: float | None = None) -> None:
        cooldown = DEFAULT_COOLDOWN_S if seconds is None else seconds
        self.cooldown_until = time.monotonic() + max(0.0, cooldown)

    def describe(self) -> dict:
        """Манифест прогона: чем отвечал провайдер в батарее."""
        return {"name": self.name, "model": self.model}


def _cooldown_seconds() -> float:
    return _int_env("LLM_FAILOVER_COOLDOWN_SEC", DEFAULT_COOLDOWN_S)


def _make_client(base_url: str, api_key: str, *, timeout_s: float, anonymize: bool = False):
    from openai import AsyncOpenAI

    client = AsyncOpenAI(
        base_url=base_url,
        api_key=api_key or "none",
        max_retries=0,  # ретраи наши: они меняют провайдера, а не повторяют тот же
        http_client=_chat_client(base_url, api_key, timeout_s=timeout_s),
    )
    if anonymize:
        from inference.anonymizer import MaskedAsyncOpenAI

        client = MaskedAsyncOpenAI(client)
    return client


def _env_str(key: str, default: str = "") -> str:
    """Переменная окружения или строка .env (--env-file uvicorn их не кладёт в environ)."""
    value = os.environ.get(key)
    if value is None:
        try:
            from core import config

            value = getattr(config, "env_file", {}).get(key)
        except Exception:  # noqa: BLE001 — без config остаётся default
            value = None
    return str(value if value is not None and value != "" else default).strip()


def _provider_from_env(name: str) -> Provider | None:
    """LLM_<ИМЯ>_* → Provider; без BASE_URL или MODEL провайдер пропускается.

    Значение окружения важнее .env: демо отказов (мёртвый LLM_CLOUD_BASE_URL
    в переменной процесса) должно перекрывать строку .env, иначе «облако
    упало» не сымитировать без правки файла.
    """
    prefix = f"LLM_{name.upper()}_"
    from core import config

    def env(key: str, default: str = "") -> str:
        value = os.environ.get(key)
        if value is None:
            value = getattr(config, "env_file", {}).get(key, default)
        return str(value or default).strip()

    base = env(f"{prefix}BASE_URL") or _env_str(f"{prefix}BASE_URL")
    model = env(f"{prefix}MODEL") or _env_str(f"{prefix}MODEL")
    if not base or not model:
        return None
    api_key = env(f"{prefix}API_KEY") or _env_str(f"{prefix}API_KEY")
    stack = (env(f"{prefix}STACK") or _env_str(f"{prefix}STACK")).lower()
    timeout_s = float(_int_env("LLM_TIMEOUT_SEC", TAIL_TIMEOUT_S))
    # облачные данные не уходят за периметр без маскирования PII
    anonymize = (
        name.lower() == "cloud"
        and os.environ.get("ANONYMIZE_CLOUD", "1") not in ("0", "", "false", "False")
    )
    return Provider(
        name=name.lower(),
        model=model,
        client=_make_client(base, api_key, timeout_s=timeout_s, anonymize=anonymize),
        base_url=base.rstrip("/"),
        stack=stack,
        timeout_s=timeout_s,
    )


def setup_pool() -> list[Provider]:
    """Собрать пул из .env по LLM_PROVIDER_ORDER; пустой пул — SystemExit."""
    from core import config

    order_value = os.environ.get("LLM_PROVIDER_ORDER")
    if order_value is None:
        order_value = getattr(config, "env_file", {}).get("LLM_PROVIDER_ORDER", "")
    order = [n.strip().lower() for n in str(order_value).split(",") if n.strip()]
    providers = [p for p in (_provider_from_env(n) for n in order) if p is not None]
    if not providers:
        raise SystemExit(
            "пул провайдеров пуст: задайте LLM_PROVIDER_ORDER и LLM_<ИМЯ>_BASE_URL/MODEL в .env"
        )
    PROVIDERS.clear()
    PROVIDERS.extend(providers)
    TRACE_PROVIDERS.clear()
    log.info("provider pool: %s", [p.name for p in PROVIDERS])
    return list(PROVIDERS)


def enabled() -> bool:
    return bool(PROVIDERS)


def _is_retryable(exc: BaseException) -> bool:
    """429 / 5xx / таймаут / сетевой сбой — можно увести вызов к другому."""
    if isinstance(exc, (APITimeoutError, APIConnectionError, httpx.TimeoutException, httpx.TransportError)):
        return True
    if isinstance(exc, APIStatusError):
        status = exc.status_code or 0
        return status == 429 or 500 <= status < 600
    return False


def _is_model_output_error(exc: BaseException) -> bool:
    """Битый структурированный выход модели: повтор не поможет, нужен repair.

    ModelBehaviorError — модель ответила не по схеме (или не JSON). Это не
    сбой провайдера: провайдер сохраняется, а решение — guided/repair в
    вызывающем коде (app/planner.py).
    """
    from agents.exceptions import ModelBehaviorError

    return isinstance(exc, ModelBehaviorError)


def _named(name: str) -> Provider | None:
    return next((p for p in PROVIDERS if p.name == name), None)


def _needs_smaller_context(exc: BaseException) -> bool:
    """4xx о превышении окна — не ошибка схемы: ходу нужна модель с окном больше."""
    if not isinstance(exc, APIStatusError) or exc.status_code != 400:
        return False
    text = str(exc).lower()
    return "context" in text or "tokens" in text


def _first_live() -> Provider | None:
    now = time.monotonic()
    return next((p for p in PROVIDERS if p.live(now)), None)


def _fallback_chain(trace_id: str) -> list[Provider]:
    """Sticky-провайдер хода первым, остальные — по порядку пула.

    Ход, который исполнил локальный агент, остаётся локальным до конца:
    иначе данные агента уходили в облако на редактора. Ход, где локаль
    не отвечала (планировщик упал в облако), а исполнил локальный агент,
    переезжает на локаль и после него; обратное (облако → локаль) —
    только по router, поэтому облако не подменяется локалью посреди хода.
    """
    preferred = _named(TRACE_PROVIDERS.get(trace_id, "")) if trace_id else None
    chain = [preferred] if preferred else []
    if trace_id and preferred is None:  # ход не закреплён: закрепляем при первом вызове
        live = _first_live()
        if live is not None:
            TRACE_PROVIDERS[trace_id] = live.name
            chain.append(live)
    chain += [p for p in PROVIDERS if p not in chain]
    return chain


def resolve(trace_id: str, agent_id: str = "") -> Provider:
    """Провайдер хода: sticky по trace_id, без решения — первый живой."""
    sticky = _named(TRACE_PROVIDERS.get(trace_id, "")) if trace_id else None
    if sticky is not None:
        return sticky
    provider = _first_live()
    if provider is None:  # все в кулдауне: отдаём первый, пусть падает громко
        provider = PROVIDERS[0]
    if trace_id:
        TRACE_PROVIDERS[trace_id] = provider.name
    return provider


async def route_turn(trace_id: str, message: str) -> str:
    """Трек хода приклеивает его к провайдеру; ROUTING_MODE=off — не решает.

    Таблица «трек → провайдер» — в inference.router (шаг малых моделей):
    здесь только закрепление по решению классификатора.
    """
    mode = (os.environ.get("ROUTING_MODE") or _file_env("ROUTING_MODE", "off")).strip().lower()
    if mode in ("", "off") or not PROVIDERS:
        return ""
    try:
        from inference import router

        if mode == "prompt":
            track = await _classify_prompt_via_runner(router, message, trace_id)
        else:
            track = router.classify(message)
        target = router.provider_for(track)
    except Exception:  # noqa: BLE001 — до шага router routing не работает
        return ""
    provider = _named(target) if target else None
    if provider is None or not provider.live():
        return ""
    TRACE_PROVIDERS[trace_id] = provider.name
    return track


def _file_env(key: str, default: str = "") -> str:
    """Значение из .env: uvicorn с --env-file не кладёт .env в окружение."""
    try:
        from core import config

        return str(getattr(config, "env_file", {}).get(key, "") or default)
    except Exception:  # noqa: BLE001 — без config остаётся os.environ
        return default


async def _classify_prompt_via_runner(router, message: str, trace_id: str) -> str:
    """Промпт-режим внутри хода: один вызов SDK с TrackModel через пул.

    TrackModel возвращает "track:<трек>"; если SDK не отдал строку —
    откатываемся на правило, трек будет в любом случае.
    """
    from agents import Agent, Runner

    agent = Agent(name="router", instructions="Классифицируй запрос клиента.", model=TrackModel())
    try:
        result = await Runner.run(agent, message)
        text = str(result.final_output or "")
        if text.startswith("track:"):
            return text.split(":", 1)[1].strip()
    except Exception:  # noqa: BLE001 — промпт-режим откатывается на правило
        pass
    return router.classify(message)


def version_of(provider: Provider) -> str:
    """Версия модельного слоя для провайдера (выпуск: из versions.json)."""
    try:
        data = json.loads((ROOT / "versions.json").read_text(encoding="utf-8"))
        release = data.get("releases", {}).get(data.get("current", ""), {})
        if release.get("provider", {}).get("name") == provider.name:
            return data.get("current", "")
    except (OSError, ValueError):
        pass
    return ""


class ModelOutputError(RuntimeError):
    """Модель ответила не по схеме: провайдер тот же, чинит вызывающий (repair)."""

    def __init__(self, provider: str, detail: str) -> None:
        self.provider = provider
        self.detail = detail
        super().__init__(f"битый выход модели ({provider}): {detail}")


class ChatCompletionsProxy:
    """Фасад облачного AsyncOpenAI для SDK: параметры хода всегда в теле.

    OpenAIChatCompletionsModel отдаёт create(capped=False): SDK срезает поля
    хода, вернувшись к дефолтам модели. У локали и у дешёвых шлюзов нет
    «дефолтов» — max_tokens тогда не ограничен, thinking включён, n_ctx
    неизвестен. Фасад отдаёт .chat.completions.create с тем же ответом, что
    AsyncOpenAI, но форсит extra_body (capped=True) и дописывает max_tokens.
    """

    def __init__(self, client: Any, extra_body: dict) -> None:
        self._client = client
        self._extra = dict(extra_body or {})
        # оболочка привязана к одному провайдеру: вызывающий код берёт модель
        # через _run() правильно, а не «какой-нибудь» первый из пула
        self.provider = None
        self.chat = _ChatProxy(client.chat, self._extra)

    def __getattr__(self, item):
        return getattr(self._client, item)


class _ChatProxy:
    def __init__(self, chat: Any, extra_body: dict) -> None:
        self._chat = chat
        self._extra = extra_body
        self.completions = _CompletionsProxy(chat.completions, extra_body)

    def __getattr__(self, item):
        return getattr(self._chat, item)


class _CompletionsProxy:
    def __init__(self, completions: Any, extra_body: dict) -> None:
        self._completions = completions
        self._extra = extra_body
        # что последний вызов модели сделал с инструментами: None — до первого
        # вызова, "dialogue" — диалог с инструментами, "guided" — без них
        self.last_tool_choice: str | None = None

    def __getattr__(self, item):
        return getattr(self._completions, item)

    async def create(self, *args, capped: bool = False, **kwargs):
        body = dict(self._extra)
        if kwargs.get("extra_body"):
            body.update(kwargs.pop("extra_body"))
        kwargs.pop("extra_body", None)
        if isinstance(kwargs.get("max_tokens"), Omit):
            kwargs.pop("max_tokens")
        if kwargs.get("max_tokens") is None and body.get("max_tokens"):
            kwargs["max_tokens"] = body["max_tokens"]
        body.pop("max_tokens", None)
        kwargs.pop("store", None)  # chat/completions такого поля не знает
        seed = _int_env("LLM_SEED", 0)
        if seed and isinstance(kwargs.get("seed"), Omit):
            kwargs["seed"] = seed
        guided = _plan_guided() and kwargs.get("tools") and kwargs.get("response_format")
        if guided:
            # вердикт-план без инструментов: план вызовов не содержат, а
            # тул-схемы в контексте уводят малую модель в «разум» до потолка
            kwargs["tools"] = []
            kwargs["tool_choice"] = "none"
        kwargs.pop("response_format", None)
        self.last_tool_choice = "guided" if guided else "dialogue"
        return await self._completions.create(*args, extra_body=body, **kwargs)


def _plan_guided() -> bool:
    return _env_str("LLM_PLAN_VIA_GUIDED", "1") not in ("0", "false", "False")


class TrackModel:
    """Модель, которую SDK зовёт вместо OpenAIChatCompletionsModel в prompt-режиме.

    Классификатор трека — один вызов guided (inference.guided): ответ
    {"track": …} → строка "track:<трек>", которую разбирает route_turn.
    Так промпт-режим работает и внутри хода, а не только на батарее.
    """

    async def get_response(self, *args, **kwargs):
        from agents.models.interface import ModelResponse
        from agents.usage import Usage
        from inference.guided import guided_chat
        from inference.router import TRACKS, classify

        message = " ".join(
            str(item.get("content") if isinstance(item, dict) else item)
            for item in (kwargs.get("input") or [])
        )
        schema = {
            "type": "object",
            "properties": {"track": {"type": "string", "enum": list(TRACKS)}},
            "required": ["track"],
        }
        try:
            data, usage = await guided_chat(
                [{"role": "user", "content": message}], schema, with_usage=True
            )
            track = str((data or {}).get("track") or "").lower()
            if track not in TRACKS:
                track = classify(message)
        except Exception:  # noqa: BLE001 — промпт-режим откатывается на правило
            track, usage = classify(message), None
        return ModelResponse(
            output=[],
            usage=usage or Usage(),
            response_id=None,
            request_id=None,
            final_output=f"track:{track}",
        )


def _proxied(provider: Provider) -> Any:
    extra = _extra_body(provider.name)
    seed = _int_env("LLM_SEED", 0)
    if not extra and not seed and not _plan_guided():
        return provider.client
    proxy = ChatCompletionsProxy(provider.client, extra)
    proxy.provider = provider
    return proxy


async def run(agent, run_input, *, trace_id: str = "", agent_id: str = "") -> tuple[Any, Provider]:
    """Runner.run агента на провайдере хода; 429/5xx/таймаут — следующий провайдер."""
    import dataclasses

    from agents import OpenAIChatCompletionsModel, Runner

    errors: list[str] = []
    max_turns = _int_env("LLM_MAX_TURNS", DEFAULT_MAX_TURNS)
    attempted = False
    for provider in _fallback_chain(trace_id):
        if not provider.live():
            errors.append(f"{provider.name}: кулдаун")
            continue
        attempted = True
        # окно не проверяем эвристикой: замеры (216→166 токенов на один вход)
        # показали, что символы/токены расходятся — ложный «перерос» отправлял
        # ход в облако или оставлял пул без провайдеров. Реальное переполнение
        # даёт 400, и его ловит ветка ниже.
        model = OpenAIChatCompletionsModel(model=provider.model, openai_client=_proxied(provider))
        routed = dataclasses.replace(agent, model=model)
        try:
            result = await Runner.run(routed, run_input, max_turns=max_turns)
        except Exception as e:  # noqa: BLE001 — решение «ретраить или нет» ниже
            if _is_model_output_error(e):
                # битый структурированный выход — не сбой провайдера: решение
                # принимает вызывающий код (guided/repair у плана)
                provider.last_error = repr(e)[:200]
                raise ModelOutputError(provider.name, repr(e)[:200]) from e
            if not (_is_retryable(e) or _needs_smaller_context(e)):
                # облако упёрлось в лимит входа (длинный лог): это не сбой
                # провайдера, но и не решение вызывающего — следующий провайдер
                # с меньшим окном может принять ход, а кулдаун не нужен
                if type(e).__name__.endswith("InputError") and "token" in str(e).lower():
                    provider.last_error = repr(e)[:200]
                    errors.append(f"{provider.name}: {provider.last_error}")
                    log.warning("provider %s: вход больше лимита — следую провайдеру", provider.name)
                    continue
                raise
            provider.last_error = repr(e)[:200]
            provider.cool_down(_cooldown_seconds())
            errors.append(f"{provider.name}: {provider.last_error}")
            log.warning("provider %s failed over: %s", provider.name, provider.last_error)
            continue
        if trace_id:
            TRACE_PROVIDERS[trace_id] = provider.name
        name = str(agent_id or "")
        if provider.name == "local" and name and "планировщик" not in name:
            # локаль исполнила содержательный шаг: редактор и дальше — на
            # локали, чтобы данные клиента не уходили в облако посреди хода
            current = _named(TRACE_PROVIDERS.get(trace_id, "")) if trace_id else None
            if trace_id and current is not None and current.name != "local" and current.live():
                TRACE_PROVIDERS[trace_id] = "local"
        return result, provider
    if not attempted:
        raise RuntimeError(
            "живых провайдеров нет — все в кулдауне или пул пуст: " + "; ".join(errors)
        )
    raise RuntimeError("пул провайдеров исчерпан: " + "; ".join(errors))
