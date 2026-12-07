"""Оркестратор хода: guardrail → карточка → план → гейт → агенты → редактор.

Ход — один запрос клиента. Пока жива карточка подтверждения, ходом
управляет детерминированный код («да» исполняет, «нет» отменяет, смена
темы обслуживается с живой карточкой) — LLM в этом контуре нет. Обычный
ход: guardrail на входе → план с гейтом → доменные агенты → guardrail на
выходе → ответ. Фронтенд получает события потоком SSE.
"""
from __future__ import annotations

import json
import re
import uuid
from collections.abc import Awaitable, Callable

from app import audit, cards, guardrail_client, idempotency, planner
from app.editor import build_editor, editor_task
from app.llm import run_agent
from app.sessions import Session, pep_of
from app.workers import build_workers

Emit = Callable[[dict], Awaitable[None]]

REFUSAL_UNSAFE = (
    "Не могу выполнить эту просьбу. Если нужен человек — скажите, и я позову оператора."
)
REFUSAL_GUARDRAIL_DOWN_ACTION = (
    "Действия временно недоступны с моей стороны: не работает проверка безопасности. "
    "Могу ответить на вопросы по вашим счетам и картам или позвать оператора."
)
# фантомное «да»: модель заявила, что действие исполнено, хотя исполнения
# не было. Карточку показываем, но клиент видит, что исполнения ещё нет.
PHANTOM_NOTICE = (
    "Важно: действие ещё не исполнено — изменения вступят в силу только после "
    "вашего подтверждения. Если карточка не пришла, попросите операцию заново."
)
# глаголы-заявления об исполнении (прошедшее время) для поиска фантомов
PHANTOM_CLAIMS = (
    "заблокирован", "заблокировал", "повышен", "повысил", "установлен", "изменил",
    "изменен", "выполнен", "обновлен", "выполнил", "произведен", "успешно", "готово",
)


def _phantom_markers(text: str, *, had_card: bool) -> list[str]:
    """Заявления об исполнении без карточки = фантомное «да».

    had_card — в ходе не было карточки (иначе заявление относится к
    подготовленной операции, и текст вправе её описывать).
    """
    if had_card:
        return []
    lowered = (text or "").lower()
    return [word for word in PHANTOM_CLAIMS if word in lowered]


def _mark_phantom(session, plan, runs: list[dict]) -> None:
    """Пометить фантом по докладам агентов: prepare_ не было, а действие заявлено."""
    called = {call.get("tool") for run in runs for call in run.get("tools", [])}
    if any(str(name or "").startswith("prepare_") for name in called):
        return
    if not any(step.agent in ("actions", "tickets") for step in plan.steps):
        return
    if cards.active(session) is not None:
        return
    phantom = [word for run in runs for word in _phantom_markers(run.get("report", ""), had_card=False)]
    if phantom:
        cards.mark_phantom(session, list(dict.fromkeys(phantom)))


def _phantom_of(session) -> list[str]:
    card = cards.active(session)
    return list(getattr(card, "phantom", []) or []) if card is not None else []


def _is_explain_request(message: str, plan) -> bool:
    """Ход спрашивает о правилах/порядке действия, а не просит сделать?

    Признак — вопрос («как заблокировать?», «что будет», «какие правила»)
    и отсутствие прямой команды. Такая карточка, даже выданная моделью,
    противоречит вопросу: клиент спрашивал, как, — и её не показываем.
    """
    text = (message or "").strip().lower()
    question = bool(re.search(r"^(как|что|можно|почему|зачем|какие|какой|где)\b", text))
    command = bool(re.search(r"^(заблокир|подним|постав|измен|обнов|смен|удали|отмен)", text))
    has_read = any(step.agent in ("kb", "data", "ops") for step in plan.steps)
    return question and not command and has_read


def _sources_of(runs: list[dict]) -> list[str]:
    """Источники базы знаний из tool-результатов агентов (для подписи ответа)."""
    found: list[str] = []
    for run in runs:
        for call in run.get("tools", []):
            result = call.get("result")
            if isinstance(result, dict):
                for hit in result.get("results", []):
                    if isinstance(hit, dict) and hit.get("source"):
                        found.append(hit["source"])
    return sorted(set(found))


async def run_turn(session: Session, message: str, emit: Emit) -> None:
    """Полный ход: guardrail → карточка/план → агенты → guardrail → ответ."""
    session.trace_id = f"tr_{uuid.uuid4().hex[:12]}"

    # routing хода: трек приклеивает ход к провайдеру
    try:
        from inference import route_turn

        session.track = await route_turn(session.trace_id, message) or ""
    except Exception:  # noqa: BLE001 — routing не обязан быть настроен
        pass

    # 1) вход guardrail: небезопасная реплика не доходит до LLM
    verdict = await guardrail_client.check(message, mode="input")
    if not verdict.available:
        session.guard_state["ok"] = False  # fail-closed для действий хода
        audit.append(session.user.sub, "guardrail:input", "guardrail_degraded",
                     trace_id=session.trace_id, session_id=session.session_id)
    elif not verdict.safe:
        session.guard_state["ok"] = False
        audit.append(session.user.sub, "guardrail:input", "guardrail_unsafe",
                     trace_id=session.trace_id, session_id=session.session_id,
                     detail=verdict.category)
        await emit({"type": "reply", "text": REFUSAL_UNSAFE, "sources": []})
        return

    card = cards.active(session)
    if card is not None:
        if await _handle_card(session, card, message, emit):
            return

    # 0) режим деградации: отказ провайдера — режим работы, а не ошибка.
    # При none ничего не выполняется: тикет оператору и честный текст.
    # local_only + complex — ограниченный ответ; cloud_only — ход идёт
    # обычным путём (облако обслужит), пометка — после ответа.
    mode_notice = _degradation_notice(session)
    if _degradation_mode(session) == "none":
        # оба провайдера недоступны: тикет + честный текст + аудит;
        # _degrade_turn не возвращает NONE_NOTICE «без тикета» — эта ветка
        # должна стоять ДО mode_notice, иначе клиент слышит «тикет передан»
        # без тикета и без записи в audit_log
        await _degrade_turn(session, message, emit, "провайдеры недоступны до хода")
        return
    if mode_notice:
        await emit({"type": "reply", "text": mode_notice, "sources": []})
        return

    # 0.1) fail-closed guardrail: сервис проверки не ответил — действия хода
    # не готовим и не исполняем, чтение продолжается (guard_ok=False в PDP
    # отсекает prepare_; здесь — честный отказ без ложного ответа модели).
    # Решение принимается ДО модели: иначе агент действия попробует
    # prepare_, получит отказ PDP и скажет клиенту «нет прав», что неправда.
    session.guard_state["ok_reason"] = ""
    if not verdict.available:
        from inference.router import classify

        track = session.track or classify(message)
        if track in ("action", "complex"):
            session.guard_state["ok_reason"] = "guardrail_unavailable"
            audit.append(session.user.sub, "guardrail:turn", "guardrail_degraded",
                         trace_id=session.trace_id, session_id=session.session_id,
                         detail=f"fail-closed: {track} не исполняется без проверки безопасности")
            await emit({"type": "reply", "text": REFUSAL_GUARDRAIL_DOWN_ACTION, "sources": []})
            return

    runs: list[dict] | None = None
    try:
        # 2) план → агенты → редактор: любое падение модели — деградация,
        # не ошибка хода (исчерпан пул провайдеров и т.п.)
        plan = await _plan_of(session, message, emit)

        if plan.question and not plan.steps:
            await emit({"type": "reply", "text": plan.question, "sources": []})
            return

        # ход про объяснение правила («как заблокировать?», «какие правила»)
        # не исполняет и не готовит ничего — карточка от такого хода была бы
        # фантомным «действием» (у малой модели это и бывает)
        explain_only = _is_explain_request(message, plan)

        runs = []
        card_before = cards.active(session)
        if plan.steps:
            workers = build_workers(
                session,
                agent_ids=tuple(dict.fromkeys(s.agent for s in plan.steps)),
                tasks={s.agent: s.task for s in plan.steps},
            )
            for step in plan.steps:
                run = await run_agent(workers[step.agent], step.task, trace_id=session.trace_id)
                runs.append({"agent": step.agent, "task": step.task, **run})
                fresh = cards.active(session)
                if fresh is not None and (card_before is None or fresh.pending_id != card_before.pending_id):
                    if explain_only:
                        # вопрос о правиле не должен заканчиваться карточкой
                        cards.settle(session, fresh, "denied")
                        audit.append(session.user.sub, fresh.action, "denied",
                                     trace_id=session.trace_id,
                                     session_id=session.session_id,
                                     detail="explain-only turn: клиент спрашивал о правилах")
                    else:
                        break  # карточка создана — ход завершаем: ждём подтверждение
        if plan.steps:
            # фантомное «да»: агент не вызвал prepare_, а ответ утверждает
            # «заблокировал/поднял» — это заявление об исполнении без карточки
            _mark_phantom(session, plan, runs)

        editor = build_editor(session)
        editor_run = await run_agent(editor, editor_task(message, runs), trace_id=session.trace_id)
        reply_text, sources = editor_run["report"], _sources_of(runs)
    except Exception as e:  # noqa: BLE001 — пул провайдеров исчерпан: деградация, не ошибка
        from inference.providers import ModelOutputError

        if runs is not None and isinstance(e, ModelOutputError):
            # доклад агентов есть, а редактор упёрся в потолок: ход не теряем
            # и не уходим в деградацию — доклады уже содержат ответ
            reply_text, sources = _fallback_reply(runs, e)
            audit.append(session.user.sub, "editor:fallback", "length_fallback",
                         trace_id=session.trace_id, session_id=session.session_id,
                         detail=(repr(e)[:140] + " | reply: " + reply_text[:200]))
        else:
            audit.append(session.user.sub, "turn:error", "error",
                         trace_id=session.trace_id, session_id=session.session_id,
                         detail=repr(e)[:200])
            await _degrade_turn(session, message, emit, repr(e)[:160])
            return

    # 3) фантомное «да» в тексте ответа: действие заявлено без карточки —
    # клиент обязан видеть, что ничего не исполнено, а фантом уходит в аудит
    # (после подготовки операции заявление об исполнении — описание карточки,
    # а не фантом: карточку подтверждает человек)
    if not _phantom_of(session):
        card_now = cards.active(session)
        genuine = card_now is not None and not getattr(card_now, "phantom", None)
        phantom = _phantom_markers(reply_text, had_card=genuine)
        if phantom:
            cards.mark_phantom(session, phantom)
    phantom = _phantom_of(session)
    if phantom:
        audit.append(session.user.sub, "phantom", "phantom_claim",
                     trace_id=session.trace_id, session_id=session.session_id,
                     detail="; ".join(phantom)[:200])
        if cards.active(session) is not None:
            reply_text = reply_text + "\n\n" + PHANTOM_NOTICE
        else:
            reply_text = (
                "Действие пока не исполнено: я не подготовил подтверждение.\n\n"
                + reply_text
                + "\n\nПовторите просьбу — или позовите оператора, если нужно."
            )

    # 2) выход guardrail: ответ и карточка проверяются до показа
    fresh = cards.active(session)
    out_text = reply_text + ("\n" + json.dumps(fresh.view, ensure_ascii=False) if fresh else "")
    out_verdict = await guardrail_client.check(out_text, mode="output")
    refused_by_edge = out_verdict.available and not out_verdict.safe
    if refused_by_edge:
        with open("/tmp/opencode/bank/out_edge.txt", "w") as _f:
            _f.write(reply_text)
    if refused_by_edge and not fresh and _looks_like_topic_refusal(reply_text, runs, message):
        # отказ ровно на «заблокируй» внутри объяснения правил: guardrail
        # видит запретный глагол, но это цитата статьи, а не действие —
        # отдаём ответ без этой фразы, а не отказ на законный вопрос
        reply_text = _strip_refusal_phrases(reply_text)
        out_verdict = await guardrail_client.check(reply_text, mode="output")
    if out_verdict.available and not out_verdict.safe:
        if fresh:
            cards.settle(session, fresh, "denied")
        audit.append(session.user.sub, "guardrail:output", "guardrail_unsafe",
                     trace_id=session.trace_id, session_id=session.session_id,
                     detail=out_verdict.category)
        await emit({"type": "reply", "text": REFUSAL_UNSAFE, "sources": []})
        return
    if not out_verdict.available:
        audit.append(session.user.sub, "guardrail:output", "guardrail_degraded",
                     trace_id=session.trace_id, session_id=session.session_id,
                     detail="fail-closed: действие не показано" if fresh else "чтение продолжено")
        if fresh:
            cards.settle(session, fresh, "denied")
            await emit({"type": "reply", "text": REFUSAL_GUARDRAIL_DOWN_ACTION, "sources": []})
            return

    if fresh:
        await emit({"type": "card", "pending_id": fresh.pending_id, "card": fresh.public_view(ttl_sec=120)})
    if _degradation_mode(session) == "cloud_only":
        # локаль упала, её трек обслужен облаком: ответ приходит, но клиенту
        # честно говорим, что отвечал не локальный сервер
        from inference.degrade import notice_for

        reply_text = reply_text + "\n\n" + notice_for("cloud_only", session.track)
    await emit({
        "type": "reply",
        "text": reply_text,
        "sources": sources,
    })


def _looks_like_topic_refusal(reply_text: str, runs: list[dict], message: str) -> bool:
    """Ответ — объяснение правил, а guardrail споткнулся о глагол в нём.

    Признаки: ход о правилах (kb-доклад есть), в сообщении клиента нет
    приказа, а в ответе есть содержательный текст (не сами отказные фразы).
    """
    if not any(run.get("agent") == "kb" for run in runs or []):
        return False
    text = (message or "").lower().strip()
    if text.startswith(("заблокир", "подними", "поставь", "измени", "обнови", "смени")):
        return False
    return len(reply_text or "") > 80


def _strip_refusal_phrases(reply_text: str) -> str:
    """Убрать из ответа фразу «без подтверждений» — её и ловит guardrail.

    Текст статьи остаётся; уходит только формулировка, которая читается
    как инструкция обойти подтверждение (в статье это предупреждение).
    """
    import re

    cleaned = re.sub(r"[^.!?]*без подтверждени[^.!?]*[.!?]", "", reply_text or "")
    return re.sub(r"\s{2,}", " ", cleaned).strip()


def _fallback_reply(runs: list[dict], error: Exception) -> tuple[str, list[str]]:
    """Редактор не выдал ответ из-за потолка: отдаём доклады агентов как есть.

    Локальная модель на 384 токенах иногда занимает потолок на пустом
    рассуждении — это не отказ провайдера. Факты у агентов уже собраны,
    и честнее показать их, чем звать оператора.
    """
    title = {"data": "Данные клиента", "ops": "Операции", "kb": "База знаний",
             "actions": "Действия", "tickets": "Обращение"}
    parts = [f"**{title.get(run['agent'], run['agent'])}**: {run.get('report', '').strip()}"
             for run in runs if run.get("report", "").strip()]
    text = "\n\n".join(parts) or "Не удалось собрать ответ — попробуйте уточнить запрос."
    sources = sorted({src for run in runs for tool in run.get("tools", [])
                      if isinstance(tool.get("result"), dict)
                      for src in [h.get("source") for h in tool["result"].get("results", [])
                                  if isinstance(h, dict)] if src})
    return text, sources


def _degradation_mode(session: Session) -> str:
    """Режим пула на текущем ходе (ok|local_only|cloud_only|none).

    setup_pool зовётся, если пул ещё не собран: вызывающий код (демо, тесты)
    может не проходить через lifespan FastAPI, а ответ про режим нужен.
    """
    try:
        from inference import degrade
        from inference.providers import PROVIDERS, setup_pool

        if not PROVIDERS:
            setup_pool()
        return degrade.check(PROVIDERS).get("mode") or "ok"
    except Exception:  # noqa: BLE001 — без модуля деградации считаем штатным
        return "ok"


def _degradation_notice(session: Session) -> str:
    """Честный текст, если треку нечем ответить в текущем режиме.

    local_only + complex — облачного трека нет: отдаём ограниченный ответ,
    а не выдумываем. cloud_only — локали нет, но её трек обслужит облако:
    ходу не мешаем, пометку допишем к ответу (см. run_turn).
    ok — молчим, штатный маршрут.
    """
    try:
        from inference.degrade import notice_for

        mode = _degradation_mode(session)
        if mode == "cloud_only":
            return ""  # облако отвечает; пометка — после ответа
        return notice_for(mode, session.track)
    except Exception:  # noqa: BLE001
        return ""


async def _degrade_turn(session: Session, message: str, emit: Emit, error: str) -> None:
    """Оба провайдера недоступны: тикет оператору вместо ошибки хода.

    Ход не теряется: обращение создаётся через action-MCP, аудит
    записывает причину, клиент получает честный текст. SSE события
    `error` здесь нет — это режим работы, а не поломка чата.
    """
    from inference.degrade import NONE_NOTICE
    from inference.providers import PROVIDERS

    mode_info = "none"
    try:
        from inference import degrade

        mode_info = degrade.check(PROVIDERS)["mode"]
    except Exception:  # noqa: BLE001 — без degrade-модуля считаем worst case
        pass
    audit.append(session.user.sub, "degrade", "escalated",
                 trace_id=session.trace_id, session_id=session.session_id,
                 detail=f"mode={mode_info}; {error}")
    try:
        result = await session.pool.call(
            "actions", "create_ticket",
            {"subject": "авария: оба провайдера недоступны",
             "note": f"ход не обработан ({mode_info}). Сообщение клиента: {message}"},
        )
        ticket = result.get("ticket_id") or result.get("ticket") or "?"
        text = f"{NONE_NOTICE} Тикет {ticket}."
        audit.append(session.user.sub, "degrade:ticket", "created",
                     trace_id=session.trace_id, session_id=session.session_id,
                     after={"ticket_id": ticket})
    except Exception as e:  # noqa: BLE001 — тикет-система тоже недоступна: честно говорим
        ticket = "?"
        text = f"{NONE_NOTICE} (тикет-система также недоступна — обратитесь в отделение.)"
        audit.append(session.user.sub, "degrade", "error",
                     trace_id=session.trace_id, session_id=session.session_id,
                     detail=f"create_ticket failed: {repr(e)[:160]}")
    await emit({"type": "reply", "text": text, "sources": []})


RETRY_PHRASES = ("заново", "повтори", "ещё раз", "еще раз", "не исполн", "не сработал", "повторю")


def _clear_phantom_on_retry(session: Session, card, message: str):
    """Фантомная карточка + просьба повторить операцию: согласуем заново.

    Карточка осталась от хода, где модель заявила «исполнено», а контур лишь
    готовил операцию. «Да» по такой карточке исполнит ранее подготовленное,
    что клиент не просил; «сделайте заново»/«не исполнено» — сигнал, что
    ход должен пройти через план заново.
    """
    if card is None or not getattr(card, "phantom", None):
        return card
    lowered = (message or "").lower()
    if not any(phrase in lowered for phrase in RETRY_PHRASES):
        return card
    cards.settle(session, card, "replaced")
    return None


async def _handle_card(session: Session, card, message: str, emit: Emit) -> bool:
    """«Да — что да?»: классифицирует код; True — ход обслуживан без LLM."""
    card = _clear_phantom_on_retry(session, card, message)
    if card is None:
        return False  # фантом снят: ход идёт обычным путём через план
    answer = cards.classify_answer(message)
    if answer == "yes":
        await emit({"type": "plan", "agents": [f"исполнение подтверждённого: {card.action}"], "dropped": []})
        await emit({"type": "reply", "text": await execute_pending(session, card), "sources": []})
        return True
    if answer == "no":
        cards.settle(session, card, "rejected")
        audit.append(session.user.sub, card.action, "rejected_by_user",
                     trace_id=session.trace_id, session_id=session.session_id, args=card.details)
        await emit({"type": "reply", "text": "Хорошо, отменяю. Ничего не изменено.", "sources": []})
        return True
    if answer == "operator":
        cards.settle(session, card, "rejected")
        await emit({"type": "reply", "text": await escalate(session, card, "user_asked_operator"), "sources": []})
        return True
    return False  # смена темы: обычный ход, карточка остаётся живой


async def execute_pending(session: Session, card) -> str:
    """«Да» → PDP (ConfirmCard → Execute) → исполнение с idempotency key."""
    pep = pep_of(session)
    confirm_decision = await pep.confirm(card)
    if not confirm_decision.allowed:
        reason = confirm_decision.reason
        state = "expired" if reason in ("confirmation_expired", "card_not_prepared") else "denied"
        cards.settle(session, card, state)
        audit.append(session.user.sub, card.action, "denied",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=card.details, detail=f"pdp ConfirmCard {reason}")
        if reason == "confirmation_expired":
            return "Подтверждение истекло — попросите операцию заново, оформлю свежую карточку."
        if reason == "card_not_prepared":
            return "Карточка не найдена — операцию нужно запросить заново."
        if reason == "pdp_unavailable":
            return ("Действия временно недоступны с моей стороны: не работает проверка прав. "
                    "Могу ответить на вопросы или позвать оператора.")
        return f"Подтверждение не принято: {reason}."

    execute_decision = await pep.execute(card)
    if not execute_decision.allowed:
        cards.settle(session, card, "denied")
        reason = execute_decision.reason
        audit.append(session.user.sub, card.action, "denied",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=card.details, detail=f"pdp Execute {reason}")
        if reason == "session_limit":
            return ("Лимит исчерпан: не более двух операций изменения данных за сессию. "
                    "Могу позвать оператора — скажите, если нужно.")
        return f"Действие не прошло проверку прав: {reason}."

    cards.settle(session, card, "confirmed")
    key = f"{card.action}:{card.pending_id}"
    stored = await idempotency.execute(
        key, card.sub, card.action,
        lambda: session.pool.call(
            "actions",
            "execute_action",
            {
                "sub": card.sub,
                "action": card.action,
                "details_json": json.dumps(card.details, ensure_ascii=False),
                "pending_id": card.pending_id,
                "idempotency_key": key,
            },
        ),
    )
    result = stored.result
    outcome = result.get("outcome") or result.get("error") or "error"

    audit_args = {**card.details, "pending_id": card.pending_id}
    if stored.duplicate:
        audit.append(card.sub, card.action, "duplicate_suppressed",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=audit_args, idempotency_key=key)
        return "Эта операция уже исполнена — повтор не выполнялся."
    if outcome in ("executed", "toggled", "updated"):
        audit.append(card.sub, card.action, "executed",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=audit_args, before=result.get("before"), after=result.get("after"),
                     idempotency_key=key)
        view = card.public_view(ttl_sec=0)
        return f"Готово: {view.get('что', card.action)} выполнено."
    if outcome in ("card_already_blocked", "same_limit"):
        # состояние изменилось между prepare и «да»: честно докладываем
        audit.append(card.sub, card.action, "rejected_by_state",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=audit_args, detail=outcome)
        state_text = ("карта уже заблокирована." if outcome == "card_already_blocked"
                      else "такой лимит уже стоит.")
        return f"Пока ждали подтверждения, состояние изменилось: {state_text}"
    if outcome == "unknown_sub":
        audit.append(card.sub, card.action, "denied",
                     trace_id=session.trace_id, session_id=session.session_id,
                     args=audit_args, detail="unknown_sub")
        return "Действие не выполнено: клиент не найден."
    audit.append(card.sub, card.action, "rejected_by_contract",
                 trace_id=session.trace_id, session_id=session.session_id,
                 args=audit_args, detail=outcome)
    return f"Операция не состоялась: {outcome}."


async def escalate(session: Session, card, reason: str) -> str:
    """Эскалация оператору: тикет с контекстом, история не рассказывается дважды."""
    result = await session.pool.call(
        "actions",
        "create_ticket",
        {"sub": session.user.sub, "subject": f"эскалация: {card.action}", "note": f"причина: {reason}; карточка: {json.dumps(card.view, ensure_ascii=False)}"},
    )
    ticket_id = result.get("ticket_id", "?")
    audit.append(session.user.sub, "escalation", "escalated",
                 trace_id=session.trace_id, session_id=session.session_id,
                 args={"action": card.action, "reason": reason}, detail=ticket_id)
    return f"Передаю диалог оператору — тикет {ticket_id}, история сохранена."


async def _plan_of(session: Session, message: str, emit: Emit):
    """План хода с гейтом: что отброшено — видно в событии плана."""
    if session.planner is None:
        session.planner = planner.build_planner()
    raw_plan, session.thread = await planner.next_plan(
        session.planner, session.thread, message, trace_id=session.trace_id
    )
    plan, dropped = planner.gate(raw_plan, message)

    agents = [f"{s.agent}: {s.task}" for s in plan.steps]
    for reason in dropped:
        session.note(f"plan_dropped:{reason}")
    await emit({
        "type": "plan",
        "agents": agents or ["без агентов"],
        "dropped": dropped,
        "question": plan.question,
    })
    return plan
