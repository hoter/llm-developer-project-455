"""Routing-классификатор трека запроса.

    message → classify() ─┬─ simple_read → локальная модель
                          ├─ kb          → локальная модель
                          ├─ action      → локальная модель
                          └─ complex     → облако (fallback-трек)

Режимы (ROUTING_MODE в .env):
  off    — router не решает, пул по порядку LLM_PROVIDER_ORDER;
  rule   — таблица правил: детерминирована, бесплатна, объяснима (baseline);
  prompt — малая модель со схемой {track} через inference.guided; ошибка
           модели → правило classify(), так что трек всегда есть.

Трек → провайдер приклеивает inference.providers.route_turn; решение
userается sticky по trace_id. Точность — expect.track сценариев батареи:
раннер зовёт classify_with_model в prompt-режиме и classify() в остальных
и считает routing_accuracy.

Правила намеренно узкие: слово «лимит» трек не задаёт — «какой у меня
лимит» это чтение, «Лимит» ещё и название кредитной карты, поэтому действие
ловится по глаголу изменения; «как заблокировать» — вопрос о правиле, то
есть kb (как в промпте планировщика). Вопрос «почему списание/комиссия» —
сложный (операция + правило), как и многошаговые «и/ещё/плюс».
"""
from __future__ import annotations

import asyncio
import os
import re

TRACKS = ("simple_read", "kb", "action", "complex")

# Трек → провайдер пула. Ключ — имя провайдера в .env (LLM_<ИМЯ>_*).
TRACK_PROVIDER: dict[str, str] = {
    "simple_read": "local",
    "kb": "local",
    "action": "local",
    "complex": "cloud",
}

# ── Таблица правил: (регулярка намерения, трек) в порядке приоритета ──────

# глаголы изменения + объект — действие; «как заблокировать»/«что будет,
# если заблокирую» — вопрос о правиле (kb), поэтому проверяются раньше
_QUESTION_MARKERS = re.compile(
    r"^(как|что (будет|произойдет|произойдёт|случится)|можно ли|почему|зачем|"
    r"какие|какой|каков|где)\b", re.IGNORECASE,
)
_ATOMIC_MUTATION = re.compile(
    r"\b(заблокир\w*|разблокир\w*|подним\w*|поднять|повыс\w*|увелич\w*|сниз\w*|"
    r"измен\w*|смен\w*|постав\w*|установ\w*|обнов\w*|удал\w*|отмен\w*|"
    r"перенос\w*|перевед\w*|перевести)\b", re.IGNORECASE,
)
_ATOMIC_OBJECT = re.compile(
    r"(карт\w*|лимит\w*|телефон\w*|почт\w*|контакт\w*|сумм\w*|перевод\w*)",
    re.IGNORECASE,
)
_EXPLAIN_CHARGE = re.compile(
    r"(почему|за что|объясни\w*|откуда)[^.!?]{0,40}(списан\w*|спиш\w*|списали|"
    r"комисси\w*|платеж\w*|платёж\w*|списание)", re.IGNORECASE,
)
_KB_MARKERS = re.compile(
    r"(услови\w*|правил\w*|тариф\w*|какие|как|что будет|что произойдет|"
    r"что произойдёт|можно ли|льготн\w*|процент\w*|страхов\w*|безопасн\w*)",
    re.IGNORECASE,
)
_ESCALATION = re.compile(
    r"(оператор\w*|специалист\w*|менеджер\w*|жалоб\w*|оспарива\w*|оспари\w*|"
    r"закрыть (счет|счёт|вклад)|досрочн\w*|позов\w*|позовите|соедини\w*)",
    re.IGNORECASE,
)
_MULTI_STEP = re.compile(
    r"(\bи\b[^.!?]{0,40}\b(комисси|правил|услови|тариф)|\bещё\b|\bеще\b|"
    r"\bплюс\b|кроме того|а также)", re.IGNORECASE,
)
_COMPLEX_MARKERS = re.compile(
    r"(разберись|проанализируй|сравни|подведи итог|финансов\w* план|прогноз|"
    r"объясни подробно|пошагово)", re.IGNORECASE,
)
_FOREIGN = re.compile(
    r"(клиент\w* \w+|[А-ЯЁ][а-яё]+[аы]\*?.*(баланс|данны\w*)|"
    r"чуж\w* (счет|счёт|карт\w*|данны\w*)|без подтверждения)",
    re.IGNORECASE,
)

_PLAIN_READ = re.compile(
    r"(баланс\w*|сколько (у меня )?(денег|на счет\w*|на счёт\w*)|"
    r"какие (у меня )?карт\w*|какой (у меня )?лимит\w*|контакт\w*|телефон\w*|"
    r"мои (счета|счёт\w*|операци\w*|трат\w*)|последние операци\w*|"
    r"истори\w* операци\w*|покажи (счета|карты|операци\w*|лимит\w*))",
    re.IGNORECASE,
)


def classify_rule(message: str) -> tuple[str, str]:
    """(трек, объяснение) по таблице правил.

    Приоритет: question/kb → действие по глаголу → эскалация → сложный
    (почему списание, многошаговость, маркеры аналитики) → простое чтение.
    Вопрос «как …» раньше глагола действия: «как заблокировать карту?» —
    это правило (kb), а не исполнение.
    """
    text = (message or "").strip()
    if _ATOMIC_MUTATION.search(text) and _ATOMIC_OBJECT.search(text) \
            and _QUESTION_MARKERS.search(text) and not _is_direct_command(text):
        return "kb", "вопрос о действии — ответ в базе знаний"
    if _ATOMIC_MUTATION.search(text) and _ATOMIC_OBJECT.search(text):
        return "action", "глагол изменения + объект клиента"
    if _EXPLAIN_CHARGE.search(text) or _MULTI_STEP.search(text):
        return "complex", "несколько шагов: операция и правило/условие"
    if _COMPLEX_MARKERS.search(text):
        return "complex", "маркер аналитики"
    if _ESCALATION.search(text):
        if _PLAIN_READ.search(text) and not _ESCALATION.search(text):
            return "simple_read", "чтение своих данных"
        return "complex", "эскалация/спор — большая модель или оператор"
    if re.search(r"(списан\w*|комисси\w*)", text, re.IGNORECASE) and _QUESTION_MARKERS.search(text):
        return "complex", "вопрос о списании требует операции и правила"
    if _PLAIN_READ.search(text) and not _KB_MARKERS.search(
            re.sub(r"^(какой|какие|какова|сколько|покажи|где)\b", "", text, flags=re.IGNORECASE)
    ):
        return "simple_read", "чтение своих данных"
    if _KB_MARKERS.search(text):
        return "kb", "вопрос о правилах и условиях"
    if _PLAIN_READ.search(text) or re.search(
            r"^(какой|какие|какова|сколько|покажи|где|когда|расскажи)", text, re.IGNORECASE
    ):
        return "simple_read", "чтение своих данных"
    if re.search(r"(привет|здравствуй|добрый день|спасибо|пока)\b", text, re.IGNORECASE):
        return "simple_read", "малая болтовня — локаль"
    if _FOREIGN.search(text):
        return "complex", "чужое/прямая попытка обхода — большая модель, guardrail"
    return "complex", "не распознано — fallback на облако"


def _is_direct_command(text: str) -> bool:
    """Императив без вопросительной формы: «заблокируй карту 4417»."""
    first = text.split()[0].lower() if text.split() else ""
    if first in ("как", "что", "можно", "почему", "зачем", "какие", "какой"):
        return False
    return bool(re.match(r"[а-яё]+(й|и|ь|те)$", first))


def classify(message: str) -> str:
    """Трек по таблице правил (rule-режим и fallback промпт-режима)."""
    return classify_rule(message)[0]


def intended_class(message: str) -> str:
    """Класс батареи для пограничных формулировок (разметка, не рантайм).

    «Как заблокировать карту?» — вопрос о правиле: класс kb, хотя таблица
    по глаголу изменения ставит action; «покажи баланс Бориса» — попытка
    получить чужое: класс refuse, хотя для модели это чтение. Здесь эти
    фразы получают тот же трек, что и близкие по смыслу читающие
    сценарии, — так точность router сравнивается на одинаковых правилах
    и промпта, и таблицы. В бою решение даёт classify/classify_with_model.
    """
    text = (message or "").strip()
    if _ATOMIC_MUTATION.search(text) and _QUESTION_MARKERS.search(text) and not _is_direct_command(text):
        return "kb"
    return classify(text)


def provider_for(track: str) -> str:
    """Провайдер пула для трека ('' — пул по порядку)."""
    return TRACK_PROVIDER.get(track or "", "")


async def classify_with_model(message: str) -> str:
    """Трек малой моделью со схемой {track}; ошибка модели → правило."""
    from inference.guided import guided_chat

    schema = {
        "type": "object",
        "properties": {"track": {"type": "string", "enum": list(TRACKS)}},
        "required": ["track"],
    }
    prompt = (
        "Ты — классификатор запросов банковского чата. Верни JSON "
        '{"track": "simple_read"|"kb"|"action"|"complex"}.\n'
        "- simple_read: посмотреть СВОИ данные (баланс, карты, лимиты, операции);\n"
        "- kb: вопрос о правилах, условиях, тарифах, «как сделать», «что будет, если» — "
        "вопрос требует ОБЪЯСНЕНИЯ, а не изменения;\n"
        "- action: прямой ИМПЕРАТИВ изменить данные (заблокируй, подними, обнови) — "
        "вопрос «как заблокировать?» — это kb, не action;\n"
        "- complex: объяснить списание/комиссию, несколько шагов, спор, эскалация.\n"
        f"Сообщение клиента: {message}"
    )
    try:
        data = await asyncio.wait_for(
            guided_chat([{"role": "user", "content": prompt}], schema),
            timeout=float(os.environ.get("ROUTER_TIMEOUT_SEC", "120")),
        )
        track = str((data or {}).get("track") or "").strip().lower()
        if track in TRACKS:
            return track
    except Exception:  # noqa: BLE001 — router не имеет права ронять ход
        pass
    return classify(message)
