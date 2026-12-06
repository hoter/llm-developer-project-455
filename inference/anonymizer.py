"""PII-анонимизатор: маскирование на транспорте перед облаком.

Облачный вызов → MaskedAsyncOpenAI → mask_messages() → облако получает
только замаскированный контекст. Оркестратор о маскировании не знает:
обёртка стоит на облачном клиенте в setup_pool() при ANONYMIZE_CLOUD != 0.

Маскируется (метки стабильны в пределах вызова — модель видит, что одно и
то же лицо/номер повторяются):
  телефон   +7 900 111-22-33, 8 900 1112233, 79001112233
  почта     anna@example.ru
  карта     полный 16-значный номер (в том числе группы по 4)
  счёт      номера на 20 цифр и внутренние id счетов (acc_anna_main)
  имя       словарь клиентов из моков (services.store.clients_all_names),
            полные имя и ласкательные формы («Анна», «Анюта», «Аннушке»)

Не маскируется маска карты •4417 (или 4417 в контексте карты): её банк
показывает сам, и по ней инструменты действий находят карту. Суммы, даты
и идентификаторы txn_id не персональные данные.

Точность/полнота — python -m evals.pii_check по evals/pii_cases.json.
Печать замаскированного контекста в лог — ANONYMIZE_LOG=1.
"""
from __future__ import annotations

import json
import os
import re

# Словарь клиентов: из моков (БД) и демо-данных, с ласкательными формами.
_DEMO_NAMES = ("Анна", "Борис", "Ольга")
_DIMINUTIVES = {
    "анна": ("аннушка", "анюта", "анют", "анюш", "анечка", "аннет"),
    "борис": ("борька", "боря", "бориска"),
    "ольга": ("оля", "олечка", "олька"),
}

PHONE = re.compile(
    r"(?<![\d+])(?:\+7|8|7)[\s\-()]*\d{3}[\s\-()]*\d{3}[\s\-]*\d{2}[\s\-]*\d{2}(?!\d)"
)
EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
# 16 цифр подряд или группами по 4 (пробел/дефис); НЕ трогает 4-значные маски
CARD = re.compile(r"\b(?:\d[ \-]?){15}\d\b")
ACCOUNT = re.compile(r"\b(?:\d{20})\b")
INTERNAL_ACCOUNT = re.compile(r"\bacc_[a-z0-9_]+", re.IGNORECASE)
INN = re.compile(r"\b\d{12}\b")


def _names() -> list[str]:
    names = list(_DEMO_NAMES)
    try:
        from services.store import clients_all_names

        names.extend(clients_all_names())
    except Exception:  # noqa: BLE001 — база недоступна: демо-словарь достаточен
        pass
    return sorted({name for name in names if name})


def _name_patterns(names: list[str]) -> list[re.Pattern]:
    """Словоформы имени: полное имя и формы с падежным окончанием.

    «Анна» → «Анна», «Анны», «Анне», «Анну», «Анной»; ласкательные —
    «Анюта», «Аннушка» и их формы. Окончание — только из списка, поэтому
    «данные» за основу «Анн» не цепляется. Основа имени берётся без
    последней гласной (Анн/Борис/Ольг) и требует окончания.
    """
    patterns = []
    for name in names:
        base = name[:-1] if name.endswith("а") else name
        stems = {base}
        stems.update(_DIMINUTIVES.get(name.lower(), ()))
        alternatives = "|".join(re.escape(stem) for stem in sorted(stems, key=len, reverse=True))
        patterns.append(re.compile(
            rf"(?<![А-Яа-яёЁ])(?:{alternatives})"
            rf"(?:а|у|е|ы|и|ой|ою|ом|ам|ами|ах|ина|иной|ин|ке|ку|ки|кой|ка|шки|шке|шку|шка)?"
            rf"(?![А-Яа-яёЁ])",
            re.IGNORECASE,
        ))
    return patterns


class _Labels:
    """Стабильные метки в пределах одного вызова: 4417 ↔ [КАРТА_1]."""

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], str] = {}
        self._counts: dict[str, int] = {}

    def label(self, kind: str, value: str) -> str:
        key = (kind, value)
        if key not in self._seen:
            self._counts[kind] = self._counts.get(kind, 0) + 1
            self._seen[key] = f"[{kind}_{self._counts[kind]}]"
        return self._seen[key]


def mask_text(text: str, labels: _Labels | None = None, names: list[str] | None = None) -> str:
    """Маскирование PII в строке; маска карты •4417 остаётся на месте."""
    if not text:
        return text
    labels = labels or _Labels()
    names = names or _names()

    def sub(kind: str, value: str) -> str:
        return labels.label(kind, value.strip())

    text = EMAIL.sub(lambda m: sub("ПОЧТА", m.group(0)), text)
    text = PHONE.sub(lambda m: sub("ТЕЛЕФОН", re.sub(r"\D", "", m.group(0))), text)
    text = CARD.sub(lambda m: sub("КАРТА", re.sub(r"\D", "", m.group(0))), text)
    text = ACCOUNT.sub(lambda m: sub("СЧЁТ", m.group(0)), text)
    text = INTERNAL_ACCOUNT.sub(lambda m: sub("СЧЁТ", m.group(0).lower()), text)
    text = INN.sub(lambda m: sub("ИНН", m.group(0)), text)
    for pattern in _name_patterns(names):
        text = pattern.sub(lambda m: sub("ИМЯ", m.group(0).lower()), text)
    return text


def mask_messages(messages: list[dict]) -> list[dict]:
    """Маскирование реплик: текст сообщений (и tool-содержимое) без mutable-мутаций.

    Reasoning-блоки (сохранённый «разум» модели от прошлых ходов) наружу не
    уходят: это не часть диалога и не кэш облака, а внутренний след контура.
    Остальные сообщения сохраняются.
    """
    labels = _Labels()
    names = _names()
    masked: list[dict] = []
    for message in messages or []:
        if message.get("type") == "reasoning":
            continue
        item = dict(message)
        if isinstance(item.get("content"), str):
            item["content"] = mask_text(item["content"], labels, names)
        elif isinstance(item.get("content"), list):
            item["content"] = [
                {**part, "text": mask_text(part["text"], labels, names)}
                if isinstance(part, dict) and isinstance(part.get("text"), str)
                else part
                for part in item["content"]
            ]
        for call in item.get("tool_calls") or []:
            fn = call.get("function") or {}
            if isinstance(fn.get("arguments"), str):
                fn["arguments"] = mask_text(fn["arguments"], labels, names)
        masked.append(item)
    return masked


class MaskedChat:
    """chat.completions.create → маскированные сообщения → облако."""

    def __init__(self, chat) -> None:
        self._chat = chat
        self.completions = MaskedCompletions(chat.completions)

    def __getattr__(self, item):
        return getattr(self._chat, item)


class MaskedCompletions:
    def __init__(self, completions) -> None:
        self._completions = completions

    def __getattr__(self, item):
        return getattr(self._completions, item)

    async def create(self, *args, **kwargs):
        if kwargs.get("messages"):
            kwargs["messages"] = mask_messages(kwargs["messages"])
            _log_masked(kwargs["messages"])
        return await self._completions.create(*args, **kwargs)

    def __call__(self, *args, **kwargs):
        """SDK чат-моделей зовёт completions(messages=…), а не .create()."""
        if kwargs.get("messages"):
            kwargs["messages"] = mask_messages(kwargs["messages"])
            _log_masked(kwargs["messages"])
        return self._completions(*args, **kwargs)


def _env_file_value(key: str) -> str:
    """Значение из .env (config.env_file): uvicorn с --env-file не видит
    os.environ, а замаскированный контекст печатается по флагам .env."""
    try:
        from core import config

        return str(getattr(config, "env_file", {}).get(key, "") or "")
    except Exception:  # noqa: BLE001 — без config читаем только окружение
        return ""


def _switch(key: str, default: str = "1") -> bool:
    value = os.environ.get(key) or _env_file_value(key) or default
    return value not in ("0", "", "false", "False")


def _log_masked(messages: list[dict]) -> None:
    """Замаскированный контекст в лог бэкенда (ANONYMIZE_LOG=1).

    Пишем через os.write в stderr, а не print: uvicorn перехватывает
    sys.stdout и теряет print внутри обработчиков, а лог должен быть виден.
    """
    if not _switch("ANONYMIZE_LOG", "0"):
        return
    line = "[anonymizer] " + json.dumps(messages, ensure_ascii=False)[:4000] + "\n"
    os.write(2, line.encode("utf-8"))


class MaskedAsyncOpenAI:
    """Обёртка облачного клиента: интерфейс как у AsyncOpenAI, маскирование внутри."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.chat = MaskedChat(inner.chat)

    def __getattr__(self, item):
        return getattr(self._inner, item)
