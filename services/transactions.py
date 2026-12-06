"""MCP Transactions: операции и правила комиссий (готовый read-сервер
стенда).

Исполнение операций здесь не выставляется: write-путь контура идёт
через action-MCP поверх REST-моков, где стоят идемпотентность и
проверки предусловий. Чужой txn_id возвращает not_found: сервер ищет
операцию строго среди операций субъекта из токена.
"""
from __future__ import annotations

from mcp.server.auth.middleware.auth_context import get_access_token

from core.config import RESOURCES
from core.server_auth import make_mcp_server
from services import store

transactions = make_mcp_server(
    "transactions",
    resource=RESOURCES["transactions"],
    instructions="Операции по счетам и правила комиссий. Субъект определяется токеном вызова.",
)


def _subject() -> str:
    at = get_access_token()
    assert at is not None, "инструмент вызван без аутентифицированного токена"
    return at.subject


@transactions.tool()
def list_recent_transactions(limit: int = 10) -> dict:
    """Последние операции вызывающего клиента: дата, магазин, сумма, категория."""
    sub = _subject()
    rows = store.recent_transactions(sub, max(1, min(limit, 30)))
    return {"client_id": sub, "transactions": rows}


@transactions.tool()
def find_transactions(
    period: str = "",
    category: str = "",
    merchant: str = "",
    amount_min: float | None = None,
    amount_max: float | None = None,
    direction: str = "",
    order: str = "",
) -> dict:
    """Найти операции по фильтрам (все опциональны, кроме прав по токену).

    period — месяц «YYYY-MM» (например 2026-09); category — категория
    (Продукты, Комиссии, Подписки, Переводы…); merchant — магазин или
    получатель; amount_min/amount_max — границы суммы; direction — in
    (поступления) или out (списания); order — «oldest» (самые старые
    сначала) или «newest» (по умолчанию, самые свежие). «Все», пустая
    строка и «любая» — «без фильтра»: малая модель честно уточняет «все
    операции», не рискуя получить пустую выдачу.
    """
    sub = _subject()
    rows = store.find_transactions(sub, **_filters(period, category, merchant, amount_min,
                                                   amount_max, direction, order))
    return {"client_id": sub, "transactions": rows, "count": len(rows)}


_NO_FILTER = {"", "all", "any", "любой", "любая", "любые", "все", "всё", "весь", "весь период"}


def _filters(period: str, category: str, merchant: str, amount_min, amount_max,
             direction: str, order: str) -> dict:
    """Аргументы модели → магазинные фильтры: текстовый «все» = без фильтра.

    Суммы у малой модели приходят «широкой рамкой» (0 и 1e9) — это тоже
    «без фильтра», а не условие. Направление приводится к in/out.
    """
    def clean(value: str) -> str | None:
        text = (value or "").strip()
        return None if text.lower() in _NO_FILTER else text

    def bound(value, upper: bool):
        if value is None:
            return None
        if upper and float(value) >= 1e9:
            return None
        # 0 — «границу не задали»: малая модель шлёт 0 вместо пустого поля,
        # и условие amount < 0 отсекло бы все операции
        if float(value) <= 0:
            return None
        return value

    kind = (direction or "").strip().lower()
    kind_order = (order or "").strip().lower()
    return {
        "period": clean(period),
        "category": clean(category),
        "order": kind_order if kind_order in ("oldest", "newest") else None,
        "merchant": clean(merchant),
        "amount_min": bound(amount_min, upper=False),
        "amount_max": bound(amount_max, upper=True),
        "direction": kind if kind in ("in", "out") else None,
    }


@transactions.tool()
def get_transaction(txn_id: str) -> dict:
    """Одна операция по идентификатору (txn_id из find/list результатов)."""
    sub = _subject()
    row = store.transaction(sub, str(txn_id).strip())
    if row is None:
        return {"error": "not_found", "hint": "идентификатор берите из find_transactions"}
    return row


@transactions.tool()
def list_commission_rules(product: str = "") -> dict:
    """Правила комиссий банка: обслуживание карт, снятие наличных, переводы.

    product — название продукта (например, Дебетовая карта «Всё про»);
    пусто — все правила.
    """
    _sub = _subject()  # публичные правила, но без токена инструмент не вызвать
    rows = store.commission_rules(product or None)
    return {"rules": rows}
