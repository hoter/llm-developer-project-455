"""Планировщик: план запусков доменных агентов до всякого исполнения.

План — структурированный выход LLM, но исполнению он не принадлежит:
гейт оркестратора оставляет только шаги известных агентов. Действия
(блокировка карты, лимит, контакты, обращение) идут через карточку
подтверждения и политику прав, а не напрямую.
"""
from __future__ import annotations

import os
import re
import uuid

from pydantic import AliasChoices, BaseModel, Field

READ_AGENTS = ("data", "ops", "kb")
ACTION_AGENTS = ("actions", "tickets")
# задача читающего шага, в которой просят изменить данные (это не чтение)
MUTATION_RE = re.compile(
    r"\b(блокиру|заблокируй|измени|изменить|подними|поднять|смени|поставь|установи|обнови|удали)",
    re.IGNORECASE,
)
# задача действия, в которой выбрана конкретная карта (поиск по клиенту)


class Step(BaseModel):
    """Один шаг плана — запуск одного доменного агента."""

    agent: str = Field(
        validation_alias=AliasChoices("agent", "agentName"),
        description="id агента из каталога: data, ops или kb",
    )
    task: str = Field(
        validation_alias=AliasChoices("task", "job"),
        description="задача агенту одним предложением по-русски, с точными значениями",
    )
    why: str = Field(description="зачем этот шаг — одна короткая фраза")
    action: bool = Field(description="true, только если шаг изменит данные")


class Plan(BaseModel):
    """План обработки сообщения клиента."""

    # Полей со значением по умолчанию в схеме нет: Yandex AI Studio отвечает
    # 400 «all fields must be required» на схему с необязательными полями.
    steps: list[Step] = Field(description="шаги в порядке выполнения")
    question: str | None = Field(
        description="уточняющий вопрос клиенту, если данных для плана мало, иначе null"
    )


PLANNER_PROMPT = """\
Ты — планировщик ассистента банка. Ты не общаешься с клиентом: по его
сообщению составляй план — каких доменных агентов запустить и с какими
задачами. Отвечай строго схемой Plan, без текста вокруг.

Каталог агентов:
- data (агент данных клиента) — счета, балансы, карты, лимиты, контакты.
  Инструменты: get_my_overview, get_my_cards, get_card_limits,
  get_my_contacts.
- ops (агент операций) — история операций, поиск операций, правила
  комиссий. Инструменты: list_recent_transactions, find_transactions,
  get_transaction, list_commission_rules.
- kb (агент базы знаний) — условия продуктов, правила комиссий и
  лимитов, FAQ, безопасность. Инструмент: search_kb; в докладе указывает
  источник (source).
- actions (агент действий) — блокировка карты, изменение лимита
  переводов, обновление контактов. Просьба что-то из этого сделать —
  это он, с action=true: подготовка вернёт карточку подтверждения.
- tickets (агент эскалации) — обращение живому оператору поддержки для
  запросов вне тем банка (закрытие счёта, жалобы, спорные операции на
  крупную сумму). Действие, action=true.

Правила планирования:
- вопрос о СОСТОЯНИИ денег клиента (баланс, какие карты, какой лимит,
  какие контакты) — один шаг data, даже если вопросов несколько: агент
  сам вызовет нужные инструменты;
- вопрос об ОПЕРАЦИЯХ — всегда шаг ops, не data: «найди операцию»,
  «история операций», «операции за месяц», «самая крупная трата»,
  «сколько потратил», «где списание N рублей» — это ops;
  «почему списание/комиссия» — оба шага: ops (найти операцию и правило
  комиссии) и kb (правила);
- вопрос о правилах и условиях — шаг kb;
- просьба заблокировать карту, изменить лимит, обновить телефон или
  почту — шаг actions с action=true, и в task прямо напиши команду с
  деталями («заблокировать карту •4417», «поставить месячный лимит
  200000 на •4417»); вопрос «как заблокировать» или «что будет после
  блокировки» — шаг kb, без action;
- если у клиента несколько карт, а в просьбе карта не указана —
  не угадывай: question с просьбой назвать карту (маска — последние
  4 цифры);
- запрос вне тем банка — шаг tickets с action=true;
- клиент прямо просит оформить обращение или позвать оператора — шаг
  tickets немедленно, без уточняющих вопросов: недостающие детали
  клиент изложит оператору;
- данных для плана не хватает — question и пустые steps;
- агенты не нужны (приветствие) — пустые steps.
"""

# Контракт-планировщик: для малой модели. Схема Plan — в явной форме с
# примером (какие поля, какие агенты), правила — короткими пунктами.
# Длинный каталог с описаниями инструментов уводит 4B в размышление
# вместо короткого вердикта; гейт оркестратора всё равно держит исполнение.
PLANNER_CONTRACT_PROMPT = """\
Планировщик банковского ассистента. По сообщению клиента верни JSON Plan:
{"steps": [{"agent": "data", "task": "…", "why": "…", "action": false}],
 "question": null}

Поля шага: agent — одно из data|ops|kb|actions|tickets; task — что
сделать агенту (по-русски, с деталями: маска карты, сумма, период);
why — одна фраза; action — true, только если шаг изменяет данные.

Когда какой агент:
- data: баланс, счета, карты, лимиты, контакты клиента;
- ops: операции, списания, поиск по сумме/месяцу, правила комиссий
  (одна сумма — один шаг ops на поиск операции и правило комиссии);
- kb: условия продуктов, правила, «как работает», «что будет»;
- actions: просьбы заблокировать карту, изменить лимит, телефон/почту
  (action=true); в task пиши «заблокировать карту •4417»,
  «месячный лимит 200000 на •4417»;
- tickets: просьба позвать оператора, жалоба, спор (оспаривание комиссии,
  досрочное закрытие вклада), вопрос вне тем банка (action=true).
Если не указано, какая из карт, — question: «Какую карту?» и пустые steps.
Если данных не хватает или это приветствие — пустые steps и question
(вопрос или null).

Пример. «Почему списали 590 рублей за обслуживание карты?» →
{"steps": [{"agent": "ops", "task": "найти списание 590 рублей за сентябрь и правило комиссии", "why": "нужна операция и правило", "action": false},
           {"agent": "kb", "task": "правила комиссии за обслуживание карты", "why": "нужны правила", "action": false}],
 "question": null}

Отвечай только JSON, без размышлений и текста вокруг.
"""


def build_planner():
    """Планировщик — агент со структурированным выходом Plan.

    Поколение планировщика — LLM_PLANNER_PROMPT=contract|full (по умолчанию
    contract: малой модели нужен короткий контракт, облаку — полный
    каталог). Гейт плана одинаков для обоих.
    """
    from app import llm

    full = os.environ.get("LLM_PLANNER_PROMPT", "contract").strip().lower() == "full"
    return llm.build_agent("планировщик", PLANNER_PROMPT if full else PLANNER_CONTRACT_PROMPT,
                           output_type=Plan)


INTERPRET_ACTION = (
    "INTERPRET miss: агент данных получил команду изменить данные, а исполнения "
    "у него нет — собираем шаг агента действий по каталожной формулировке команды"
)
# «команда на изменение» в задаче read-шага → что именно сделать: (действие,
# формулировка для агента действий, детали из плана/сообщения). Гейт берёт
# каталожную формулировку и проверяет её те же карточка и политика.
_ACTION_RULES: tuple[tuple[re.Pattern, str, str], ...] = (
    (re.compile(r"блокир", re.IGNORECASE), "block_card", "заблокировать карту {mask}"),
    (re.compile(r"лимит", re.IGNORECASE), "set_transfer_limit",
     "поставить {period_word} лимит {amount} на карту {mask}"),
    (re.compile(r"контакт|телефон|почт", re.IGNORECASE), "contacts_update",
     "обновить контакты: {phone} {email}"),
)


def _action_step(step: Step, message: str) -> Step | None:
    """Шаг агента действий из команды, ошибочно положенной в read-шаг."""
    if step.agent not in READ_AGENTS or not MUTATION_RE.search(step.task or ""):
        return None
    text = f"{step.task} {message}"
    for pattern, action, template in _ACTION_RULES:
        if not pattern.search(text):
            continue
        details = {
            "mask": _mask_of(text),
            "period_word": "месячный" if re.search(r"месяц|месячн", text, re.IGNORECASE) else "дневной",
            "amount": _amount_of(text),
            "phone": "",
            "email": "",
        }
        if action == "set_transfer_limit" and not details["amount"]:
            return None  # сумму назвать нечем — не выдумываем
        task = template.format(**details)
        return Step(agent="actions", task=task, why="клиент просит изменить данные", action=True)
    return None


def _mask_of(text: str) -> str:
    match = re.search(r"•?\b(\d{4})\b", text)
    return f"•{match.group(1)}" if match else "карту"


def _amount_of(text: str) -> str:
    # сумма — число перед «тыс/тысяч/млн» или после «до/на»: маска карты —
    # ровно четыре цифры сразу после «карте/маска», сумма так не выглядит
    patterns = (
        r"(\d[\d\s]*)\s*(тыс|тысяч|млн)",
        r"(?:до|на|в сумме)\s+(\d[\d\s]*)",
    )
    for pattern in patterns:
        match = re.search(pattern, text, re.IGNORECASE)
        if not match:
            continue
        value = match.group(1).replace(" ", "").strip()
        unit = (match.group(2) if match.lastindex and match.lastindex >= 2 else "") or ""
        unit = unit.lower()
        if not value.isdigit():
            continue
        if unit.startswith("тыс") or unit.startswith("тысяч"):
            return str(int(value) * 1000)
        if unit == "млн":
            return str(int(value) * 1_000_000)
        return value
    return ""


def action_selection_missing(task: str, message: str) -> bool:
    """Шаг изменения без выбора: карту подставила модель, а клиент не называл.

    Клиент назвал маску карты («карту 4417»), сумму («до 200 тысяч») или
    контакт (телефон/почта в сообщении) — выбор есть. Названо только слово
    «карта» — выбора нет: у клиента их несколько, и модель подставила одну.
    Маска в самой задаче («заблокировать карту •4417») выбором не считается:
    она могла прийти из модели.
    """
    if re.search(r"\b\d{4}\b", message or ""):
        return False
    if re.search(r"\d[\d\s]*\s*(?:тыс|тысяч|млн)", message or "", re.IGNORECASE):
        return False
    if re.search(r"\d{5,}", message or ""):
        return False
    if re.search(r"@|\+7", message or ""):
        return False
    return True


def gate(plan: Plan, message: str = "") -> tuple[Plan, list[str]]:
    """Гейт плана: read-агенты проходят без действий, действия — только
    агент действий и эскалация.

    У read-агентов действий нет по конструкции: пометку action гейт
    снимает (модель любит её ставить щедро). Неизвестные агенты —
    отбрасываются; причина попадает в трейс хода, не в исполнение.

    «Изменить» в read-шаге: малая модель кладёт просьбу изменить данные в
    шаг data/ops, где исполнения нет. Если в задаче читающего шага —
    команда (правило промпта планировщика), шаг заменяется шагом агента
    действий по каталожной формулировке (INTERPRET в трейсе) или
    отбрасывается, если исполнить нечего.

    Карта без выбора: модель подставляет карту из списка, когда клиент её
    не называл. Шаг действия с пустым выбором (action_selection_missing)
    не исполняется, а клиент получает вопрос «Какую карту?».
    """
    clean, dropped = [], []
    question = plan.question
    for step in plan.steps:
        if step.agent in ACTION_AGENTS:
            if step.action and step.agent == "actions" and action_selection_missing(step.task, message):
                dropped.append("actions: карта и сумма не названы — исполнитель их не угадывает")
                question = "Какую карту имеете в виду? Назовите последние четыре цифры."
                continue
            clean.append(step)
        elif step.agent in READ_AGENTS:
            if step.action:
                step = step.model_copy(update={"action": False})
            if MUTATION_RE.search(step.task or ""):
                action_step = _action_step(step, message)
                if action_step is not None:
                    dropped.append(INTERPRET_ACTION)
                    clean.append(action_step)
                else:
                    dropped.append(f"{step.agent}: изменение данных в read-шаге невозможно")
                continue
            clean.append(step)
        else:
            dropped.append(f"{step.agent}: агент вне каталога")
    return Plan(steps=clean, question=question), dropped


def _named_in_message(message: str) -> set[str]:
    """Что клиент назвал в сообщении: карты, лимиты, суммы.

    «Заблокируй мою карту» — ничего конкретного; «карту 4417» — маску;
    «до 200 тысяч» — сумму, а не маску. Одна зацепка — выбор клиента
    подразумевается, нет зацепок — нужно уточнение.
    """
    return set(re.findall(r"(?:\b|•)(\d{4})\b", message or ""))


def _selection_of(task: str, message: str) -> bool:
    """У просьбы изменения названа карта (маска или слово «карта»)?

    Карта названа — выбор есть. «Заблокируй мою карту» без маски и без
    «какой карты» — выбор есть: модель не угадывает, она спрашивает
    уточнение по списку карт; но если карт несколько, prepare вернёт
    available и исполнитель переспросит сам. Здесь гейт вмешивается
    только в случай, когда карта не упомянута вообще.
    """
    for text in (task or "", message or ""):
        if not text:
            continue
        if re.search(r"•?\b\d{4}\b", text) or re.search(r"карт", text, re.IGNORECASE):
            return True
    return False


def _plan_turns() -> int:
    """Круги SDK у планировщика: план — один ход, но SDK считает каждый
    круг отдельным turn (10 по умолчанию) — держим бюджет больше."""
    try:
        return int(os.environ.get("LLM_MAX_TURNS", "24"))
    except ValueError:
        return 24


async def _plan(planner, run_input, trace_id: str):
    from app.llm import run_logged

    return await run_logged(planner, run_input, trace_id=trace_id, max_turns=_plan_turns())


async def next_plan(planner, history: list, message: str, trace_id: str = ""):
    """Один вызов планировщика → (Plan, история следующего хода).

    Провайдера выбирает inference — как и для всех вызовов хода:
    sticky по trace_id держит ход на одной модели.

    Невалидный план (не JSON по схеме) — повод для repair (inference.guided):
    модель получает схему Plan явно и текст ошибки, а результат проходит
    тот же гейт оркестратора, что и обычный план.
    """
    from app.llm import run_logged
    from inference.providers import ModelOutputError

    run_input = [*history, {"role": "user", "content": message}] if history else message
    planner = repair_planner(planner)
    try:
        result = await _plan(planner, run_input, trace_id)
    except ModelOutputError as e:
        plan = await repair_plan(planner.instructions, run_input, broken=e.detail)
        _audit_repair(trace_id, e.detail)
        return plan, run_input
    plan = result.final_output
    if plan is None:
        plan = await repair_plan(planner.instructions, run_input)
        _audit_repair(trace_id, "final_output пуст")
    return plan, result.to_input_list()
    """Планировщик с контракт-промптом для repair, если генерация — full.

    Guided-repair — второй шанс малой модели: короткий контракт вместо
    длинного каталога. Облако остаётся на своём промпте.
    """
    if (os.environ.get("LLM_PLANNER_PROMPT", "contract").strip().lower() == "full"
            and getattr(planner, "instructions", "") == PLANNER_PROMPT):
        import dataclasses

        return dataclasses.replace(planner, instructions=PLANNER_CONTRACT_PROMPT)
    return planner


def repair_planner(planner):
    """Планировщик с контракт-промптом для repair, если генерация — full.

    Guided-repair — второй шанс малой модели: короткий контракт вместо
    длинного каталога. Облако остаётся на своём промпте.
    """
    if (os.environ.get("LLM_PLANNER_PROMPT", "contract").strip().lower() == "full"
            and getattr(planner, "instructions", "") == PLANNER_PROMPT):
        import dataclasses

        return dataclasses.replace(planner, instructions=PLANNER_CONTRACT_PROMPT)
    return planner


def _audit_repair(trace_id: str, detail: str) -> None:
    """След в аудите: план хода восстановлен guided/repair, а не первым ответом."""
    from app import audit

    audit.append("system", "planner:repair", "plan_repaired",
                 trace_id=trace_id, detail=detail[:160])


def _tolerant(raw: dict) -> dict:
    """Нестрогий ответ → форма Plan: у шага обязательны agent/task/why/action."""
    steps = []
    for step in raw.get("steps") or []:
        if not isinstance(step, dict) or not step.get("agent"):
            continue
        steps.append({
            "agent": str(step.get("agent")),
            "task": str(step.get("task") or ""),
            "why": str(step.get("why") or "по запросу клиента"),
            "action": bool(step.get("action", False)),
        })
    return {"steps": steps, "question": raw.get("question")}


async def repair_plan(instructions: str, run_input, broken: str = "") -> Plan:
    """Переспрос со схемой: guided_chat → Plan; битый ответ → запрос с ошибкой.

    broken — текст ошибки валидации исходного ответа: guided повторяет план
    уже с ним, а не просто «постарайся ещё раз».
    """
    from inference.guided import guided_chat

    messages = [{"role": "system", "content": instructions}]
    messages += run_input if isinstance(run_input, list) else [{"role": "user", "content": str(run_input)}]
    if broken:
        messages.append({"role": "user", "content": (
            "Ответ не соответствовал схеме Plan. Верни только JSON по схеме. "
            f"Ошибка: {broken[:300]}"
        )})
    try:
        raw = await guided_chat(messages, Plan.model_json_schema())
        return Plan.model_validate(_tolerant(raw))
    except Exception:  # noqa: BLE001 — repair не имеет права ронять ход
        return Plan(steps=[], question="Не получилось разобрать запрос — повторите, пожалуйста, иначе.")
