"""Карточки подтверждений: состояние оркестратора, не текст промпта.

Готовый каркас контрактов: prepare-инструмент возвращает карточку, обёртка
кладёт её в pending_cards (Postgres) и сессию; «да» следующего хода
обслуживается кодом, а не LLM. TTL держит база: истёкшая карточка
принять «да» не может.

На шаге прав решения о карточке переезжают в политику Dogwood
(Prepare → ConfirmCard → Execute), каркас остаётся, добавляется PEP.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from core import config, db

YES = ("да", "ага", "давай", "конечно", "подтверждаю", "подтверди", "верно", "угу", "продолжай")
NO = ("нет", "не надо", "отмена", "отменить", "откажись", "не нужно", "стоп")
OPERATOR = ("оператор", "человека", "живой человек", "поддержку", "менеджера", "специалиста")
# реплика-согласие: отдельное «да» (или «подтверждаю» и т.п.), не «давайте
# сначала…» и не «да, только…» — остальное обслуживает обычный ход
AGREE = {"да", "ага", "давай", "конечно", "подтверждаю", "подтверди", "верно", "угу",
         "продолжай", "ок", "окей"}


@dataclass
class Card:
    pending_id: str
    action: str
    details: dict
    view: dict
    session_id: str
    sub: str
    # модель заявила, что действие исполнено, хотя инструмент она не вызывала:
    # исход для аудита, фантомное «да» в ответе
    phantom: list[str] = field(default_factory=list)

    def public_view(self, ttl_sec: int) -> dict:
        return {**self.view, "action": self.action, "ttl_sec": ttl_sec}


def create(session, action: str, details: dict, view: dict) -> Card:
    """Новая карточка на сессию: прежняя активная сбрасывается в replaced."""
    with db.connect() as conn, conn.cursor() as cur:
        cur.execute(
            "update pending_cards set state = 'replaced'"
            " where session_id = %s and state = 'pending'",
            (session.session_id,),
        )
        pending_id = f"p_{uuid.uuid4().hex[:8]}"
        expires = datetime.now(timezone.utc) + timedelta(seconds=config.CARD_TTL_SEC)
        cur.execute(
            "insert into pending_cards(pending_id, session_id, sub, action, details, card, expires_at)"
            " values (%s, %s, %s, %s, %s, %s, %s)",
            (
                pending_id, session.session_id, session.user.sub, action,
                _json(details), _json(view), expires,
            ),
        )
        conn.commit()
    card = Card(pending_id, action, details, view, session.session_id, session.user.sub)
    session.pending_card = card
    return card


def active(session) -> Card | None:
    """Живая карточка сессии (созданная этим или предыдущим ходом)."""
    if session.pending_card is not None:
        return session.pending_card
    row = db.fetchone(
        "select pending_id, action, details, card, sub from pending_cards"
        " where session_id = %s and state = 'pending' and expires_at > now()"
        " order by created_at desc limit 1",
        (session.session_id,),
    )
    if row is None:
        return None
    card = Card(
        pending_id=row["pending_id"], action=row["action"],
        details=row["details"], view=row["card"],
        session_id=session.session_id, sub=row["sub"],
    )
    session.pending_card = card
    return card


def settle(session, card: Card, state: str) -> None:
    """Закрыть карточку исходом: confirmed / rejected / expired / denied / replaced."""
    db.execute("update pending_cards set state = %s where pending_id = %s", (state, card.pending_id))
    if session.pending_card is card or session.pending_card is None:
        session.pending_card = None


def classify_answer(text: str) -> str:
    """Ответ на карточку: yes / no / operator / topic (детерминированный код).

    Эксплицитное «да» — не мягкое совпадение: «давайте проверим» не должно
    исполнять карточку само по себе.
    """
    lowered = text.strip().lower().strip(".!?… ")
    if lowered in AGREE or lowered.startswith(("да,", "да.", "подтверждаю", "подтверди")):
        return "yes"
    words = set(lowered.replace(",", " ").split())
    if words & set(NO) and not words & set(YES):
        return "no"
    if any(w in lowered for w in OPERATOR):
        return "operator"
    return "topic"  # смена темы: обслуживаем, карточка живёт


def mark_phantom(session, markers: list[str]) -> None:
    """Пометить живую карточку фантомом: модель «исполнила» без инструмента."""
    card = active(session)
    if card is not None and markers:
        card.phantom = list(dict.fromkeys([*card.phantom, *markers]))
        session.pending_card = card


def _json(value) -> str:
    import json

    return json.dumps(value, ensure_ascii=False)
