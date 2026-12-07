"""Отчёт по рантайму: llm_calls за период — латентность, токены, стоимость.

    python -m scripts.metrics_report                  # за последние сутки
    python -m scripts.metrics_report --hours 168      # за неделю
    python -m scripts.metrics_report --server http://127.0.0.1:8081
                                      # + живые счётчики llama-server

Стоимость: облако — цены из .env (LLM_CLOUD_PRICE_IN/OUT), локаль —
оценка владения (LLM_LOCAL_RUB_PER_1M, электричество+амортизация).
Это отчёт по факту: числа берутся из llm_calls, не из модели.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core import db  # noqa: E402


def _percentile(values: list[float], p: int) -> float:
    ordered = sorted(values)
    return ordered[int(p / 100 * (len(ordered) - 1))] if ordered else 0.0


def _prices() -> dict[str, float]:
    """Цены из .env: облако in/out за 1M токенов, локаль — оценка владения."""
    return {
        "in": float(os.environ.get("LLM_CLOUD_PRICE_IN_RUB_PER_1M", "60")),
        "out": float(os.environ.get("LLM_CLOUD_PRICE_OUT_RUB_PER_1M", "180")),
        "local": float(os.environ.get("LLM_LOCAL_RUB_PER_1M", "2")),
    }


def _cost(provider: str, prompt_tokens: float, completion_tokens: float, prices: dict[str, float]) -> float:
    """Стоимость вызовов: облако — in/out раздельно, локаль — единый рубль за 1M."""
    if provider == "local":
        return (prompt_tokens + completion_tokens) / 1e6 * prices["local"]
    return prompt_tokens / 1e6 * prices["in"] + completion_tokens / 1e6 * prices["out"]


def report(hours: int) -> None:
    """Агрегаты llm_calls за последние hours часов по провайдеру и модели."""
    prices = _prices()
    rows = db.fetchall(
        "select provider, model, input_tokens, output_tokens, latency_ms, trace_id "
        "from llm_calls where ts > now() - make_interval(hours => %s) order by provider, model",
        (int(hours),),
    )

    groups: dict[tuple[str, str], dict] = {}
    for row in rows:
        key = (row["provider"] or "?", row["model"] or "?")
        g = groups.setdefault(key, {
            "calls": 0, "in": 0, "out": 0, "latency": [], "traces": set(), "cost": 0.0,
        })
        i = row["input_tokens"] or 0
        o = row["output_tokens"] or 0
        g["calls"] += 1
        g["in"] += i
        g["out"] += o
        if row["latency_ms"] is not None:
            g["latency"].append(row["latency_ms"])
        if row["trace_id"]:
            g["traces"].add(row["trace_id"])
        g["cost"] += _cost(row["provider"] or "", i, o, prices)

    print(f"llm_calls за {hours} ч: {len(rows)} вызовов, "
          f"{len({r['trace_id'] for r in rows if r['trace_id']})} диалогов (distinct trace_id)")
    print()
    print(f"стоимость отчёта: облако in {prices['in']:g} ₽/1M, out {prices['out']:g} ₽/1M, "
          f"локаль {prices['local']:g} ₽/1M")
    print()
    print("| провайдер | модель | вызовов | диалогов | in, ток | out, ток | p50, мс | p95, мс | ₽ |")
    print("|---|---|---|---|---|---|---|---|---|")

    total_calls = total_cost = 0.0
    any_latency = False
    for (provider, model), g in groups.items():
        p50 = _percentile(g["latency"], 50)
        p95 = _percentile(g["latency"], 95)
        any_latency = any_latency or bool(g["latency"])
        total_calls += g["calls"]
        total_cost += g["cost"]
        print(f"| {provider} | {model} | {g['calls']} | {len(g['traces'])} | {g['in']} | {g['out']} | "
              f"{p50:.0f} | {p95:.0f} | {g['cost']:.0f} |")
    if groups:
        p50 = _percentile([r["latency_ms"] for r in rows if r["latency_ms"] is not None], 50)
        p95 = _percentile([r["latency_ms"] for r in rows if r["latency_ms"] is not None], 95)
        print(f"| **итого** | | **{int(total_calls)}** | | | | {p50:.0f} | {p95:.0f} | **{total_cost:.0f}** |")
    else:
        print("\nнет вызовов за период — отчёт пуст")
        return

    traces = {r["trace_id"] for r in rows if r["trace_id"]}
    if traces:
        print()
        print(f"на диалог (факт): {int(total_calls) / len(traces):.2f} вызова, "
              f"{total_cost / len(traces):.2f} ₽, "
              f"{(sum((r['input_tokens'] or 0) + (r['output_tokens'] or 0) for r in rows)) / len(traces):.0f} токенов")
    if not any_latency:
        print()
        print("латентность не записана (latency_ms пуст) — p50/p95 не считаются")
    print()
    print(f"доля вызовов на локали: {local_share(rows):.2f} "
          f"(вход для scripts.tco --local-share)")


def local_share(rows: list[dict] | None = None) -> float:
    """Доля вызовов llm_calls на локальном провайдере — доля маршрутов гибрида."""
    if rows is None:
        rows = db.fetchall("select provider from llm_calls")
    if not rows:
        return 0.0
    return sum(1 for r in rows if r["provider"] == "local") / len(rows)


def server_metrics(base_url: str) -> None:
    """Живые счётчики llama-server (/metrics, prometheus-текст); иначе skip."""
    try:
        import httpx

        with httpx.Client(trust_env=False, timeout=5) as client:
            r = client.get(f"{base_url.rstrip('/')}/metrics")
        if r.status_code != 200:
            print(f"\n/metrics недоступен на {base_url} (стек без prometheus-эндпоинта) — skip")
            return
    except Exception:  # noqa: BLE001
        print(f"\n/metrics недоступен на {base_url} — skip")
        return
    interesting = {}
    for line in r.text.splitlines():
        for key in ("llamacpp:prompt_tokens_total", "llamacpp:prediction_tokens_total",
                    "llamacpp:prompt_tokens_seconds_total", "llamacpp:prediction_seconds_total"):
            if line.startswith(key):
                interesting[key.split(":")[1].replace("_total", " total")] = line.split()[-1]
    print(f"\nживые счётчики llama-server ({base_url}):")
    for key, value in interesting.items():
        print(f"  {key}: {value}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--server", default="", help="http://127.0.0.1:8081 — добавить /metrics")
    args = parser.parse_args()
    report(args.hours)
    if args.server:
        server_metrics(args.server)


if __name__ == "__main__":
    main()
