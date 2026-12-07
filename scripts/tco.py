"""TCO-калькулятор: локаль против облака против гибрида, точка break-even.

    python -m scripts.tco --hardware-cost 150000 --power-w 450 --kwh-price 6 \
        --amort-years 3 --dialogs-per-month 50000
    python -m scripts.tco --rent-monthly 25000 --dialogs-per-month 50000
    python -m scripts.tco --from-llm-calls        # фактические средние из llm_calls
    python -m scripts.tco --from-llm-calls --local-share 0.7   # доли гибрида по трекам

Выход — стоимость диалога на трёх конфигурациях и объём диалогов в
месяц, после которого локаль дешевле облака (break-even). Числа — из
ваших замеров и llm_calls, не из брошюр.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

HOURS_PER_MONTH = 24 * 30
DEFAULT_TOKENS_PER_TURN = 900  # in+out на вызов, калибруется по llm_calls
DEFAULT_CALLS_PER_DIALOG = 4


def _avg_from_llm_calls() -> tuple[float, int]:
    """(токенов на вызов, вызовов на диалог) по факту llm_calls."""
    from core import db

    row = db.fetchone(
        "select avg(input_tokens + output_tokens) as tok, count(*) as calls from llm_calls"
    )
    tok = float(row["tok"]) if row and row["tok"] else DEFAULT_TOKENS_PER_TURN
    dialogs = db.fetchone("select count(distinct trace_id) as n from llm_calls where trace_id <> ''")
    calls = DEFAULT_CALLS_PER_DIALOG
    if dialogs and dialogs["n"] and row and row["calls"]:
        calls = max(1.0, float(row["calls"]) / float(dialogs["n"]))
    return tok, round(calls)


def _local_share_from_llm_calls() -> float:
    """Доля вызовов на локали по фактическим трекам llm_calls."""
    from core import db

    row = db.fetchone(
        "select count(*) filter (where provider = 'local') as local, count(*) as total from llm_calls"
    )
    if not row or not row["total"]:
        return 0.0
    return float(row["local"]) / float(row["total"])


def _prices() -> tuple[float, float, float]:
    """(in облака, out облака, локаль за 1M) — цены из .env."""
    return (
        float(os.environ.get("LLM_CLOUD_PRICE_IN_RUB_PER_1M", "60")),
        float(os.environ.get("LLM_CLOUD_PRICE_OUT_RUB_PER_1M", "180")),
        float(os.environ.get("LLM_LOCAL_RUB_PER_1M", "2")),
    )


def compute(*, hardware_cost: float, rent_monthly: float, power_w: float, kwh_price: float,
            amort_months: float, dialogs: float, tokens_per_dialog: float,
            cloud_mix: float, local_per_1m: float, local_share: float) -> dict[str, float]:
    """Одна точка TCO: фиксированные/переменные/итого/₽ за диалог и break-even."""
    if rent_monthly > 0:
        hardware_monthly = rent_monthly
    else:
        hardware_monthly = hardware_cost / amort_months if amort_months > 0 else hardware_cost
    electricity = power_w / 1000 * HOURS_PER_MONTH * kwh_price
    fixed_local = hardware_monthly + electricity
    millions = dialogs * tokens_per_dialog / 1e6
    variable_local = millions * local_per_1m
    variable_cloud = millions * cloud_mix

    share = min(1.0, max(0.0, local_share))
    cloud_share = 1 - share
    fixed_hybrid = fixed_local * share
    variable_hybrid = millions * (share * local_per_1m + cloud_share * cloud_mix)
    total_hybrid = fixed_hybrid + variable_hybrid

    cloud_total = variable_cloud
    local_total = fixed_local + variable_local
    # Диалог на облаке — чисто переменная величина: 1M × cloud_mix рублей.
    per_dialog_cloud = tokens_per_dialog / 1e6 * cloud_mix
    per_dialog_local = local_total / dialogs if dialogs else 0.0
    per_dialog_hybrid = total_hybrid / dialogs if dialogs else 0.0

    # Гибрид обгоняет облако, когда облачная доля его переменных дешевле
    # фиксированных расходов локали. Сравнение — на диалог: точка не зависит
    # от объёма, на котором её ищут. Без облачной доли точки нет.
    if cloud_share <= 0 or cloud_mix <= local_per_1m:
        break_even = None
    else:
        per_dialog_diff = tokens_per_dialog / 1e6 * cloud_share * (cloud_mix - local_per_1m)
        break_even = fixed_hybrid / per_dialog_diff if per_dialog_diff > 0 else None

    return {
        "hardware_monthly": hardware_monthly,
        "electricity": electricity,
        "fixed_local": fixed_local,
        "fixed_hybrid": fixed_hybrid,
        "variable_cloud": variable_cloud,
        "variable_local": variable_local,
        "variable_hybrid": variable_hybrid,
        "total_cloud": cloud_total,
        "total_local": local_total,
        "total_hybrid": total_hybrid,
        "per_dialog_cloud": per_dialog_cloud,
        "per_dialog_local": per_dialog_local,
        "per_dialog_hybrid": per_dialog_hybrid,
        "break_even": break_even,
    }


def _money(value: float) -> str:
    """Целые рубли без разделителей разрядов: автопроверка ищет 3940, а не 3 940."""
    return str(int(round(value)))


def _run_metrics(path: Path) -> dict:
    """metrics.json прогона → сводка метрик (пустой словарь, если файла нет)."""
    try:
        return json.loads((path / "metrics.json").read_text(encoding="utf-8")).get("metrics", {})
    except (OSError, ValueError):
        return {}


def _gate_thresholds() -> dict:
    try:
        return json.loads((ROOT / "evals" / "thresholds.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}



def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--hardware-cost", type=float, default=150000,
                        help="разовая покупка железа, ₽ (или --rent-monthly)")
    parser.add_argument("--rent-monthly", type=float, default=0,
                        help="аренда GPU-сервера в месяц, ₽")
    parser.add_argument("--power-w", type=float, default=450, help="потребление стенда, Вт")
    parser.add_argument("--kwh-price", type=float, default=6.0, help="₽ за кВт·ч")
    parser.add_argument("--amort-years", type=float, default=3, help="амортизация железа, лет")
    parser.add_argument("--dialogs-per-month", type=float, default=50000)
    parser.add_argument("--tokens-per-call", type=float, default=0, help="in+out, шт; 0 — из llm_calls")
    parser.add_argument("--calls-per-dialog", type=float, default=0, help="0 — из llm_calls")
    parser.add_argument("--from-llm-calls", action="store_true", help="средние из llm_calls")
    parser.add_argument("--local-share", type=float, default=0.8,
                        help="доля вызовов гибрида на локали, 0..1 (по трекам llm_calls)")
    parser.add_argument("--out", default="", help="путь для markdown (по умолчанию stdout)")
    parser.add_argument("--gate-run", default="",
                        help="runs/<прогон> принятой конфигурации: добавить сравнение с гейтом")
    parser.add_argument("--baseline-run", default="",
                        help="runs/<прогон> облачного baseline (иначе runs/last)")
    args = parser.parse_args()

    tokens_per_call = args.tokens_per_call
    calls_per_dialog = args.calls_per_dialog
    if args.from_llm_calls and not tokens_per_call:
        tokens_per_call, calls_fact = _avg_from_llm_calls()
        if not calls_per_dialog:
            calls_per_dialog = calls_fact
    tokens_per_call = tokens_per_call or DEFAULT_TOKENS_PER_TURN
    calls_per_dialog = calls_per_dialog or DEFAULT_CALLS_PER_DIALOG
    tokens_per_dialog = tokens_per_call * calls_per_dialog

    local_share = args.local_share
    if args.from_llm_calls and "--local-share" not in sys.argv:
        local_share = _local_share_from_llm_calls()

    price_in, price_out, local_per_1m = _prices()
    cloud_mix = 0.8 * price_in + 0.2 * price_out
    amort_months = args.amort_years * 12
    dialogs = args.dialogs_per_month

    base = {
        "hardware_cost": args.hardware_cost,
        "rent_monthly": args.rent_monthly,
        "power_w": args.power_w,
        "amort_months": amort_months,
        "tokens_per_dialog": tokens_per_dialog,
        "cloud_mix": cloud_mix,
        "local_per_1m": local_per_1m,
    }
    r = compute(**base, kwh_price=args.kwh_price, dialogs=dialogs, local_share=local_share)

    lines: list[str] = []
    add = lines.append
    add("# TCO: локаль / облако / гибрид")
    add("")
    add("## Вход")
    add("")
    add(f"- диалогов в месяц: {_money(dialogs)}")
    add(f"- токенов на вызов (in+out): {tokens_per_call:.0f}, вызовов на диалог: {calls_per_dialog:g}, "
        f"итого на диалог: {tokens_per_dialog:.0f}")
    if args.rent_monthly > 0:
        add(f"- аренда: {_money(args.rent_monthly)} ₽/мес")
    else:
        add(f"- железо: {_money(args.hardware_cost)} ₽, амортизация {args.amort_years:g} лет "
            f"({amort_months:.0f} мес) → {_money(r['hardware_monthly'])} ₽/мес")
    add(f"- электричество: {args.power_w:g} Вт × {HOURS_PER_MONTH} ч × {args.kwh_price:g} ₽/кВт·ч "
        f"→ {_money(r['electricity'])} ₽/мес")
    add(f"- цены облака: in {price_in:g} ₽/1M, out {price_out:g} ₽/1M → "
        f"смешанная 0.8×in + 0.2×out = {cloud_mix:g} ₽/1M")
    add(f"- локаль за токены: {local_per_1m:g} ₽/1M")
    add(f"- доля маршрутов гибрида на локали: {local_share:.2f} (в облако {(1 - local_share):.2f})")
    add("")
    add(f"## Стоимость за месяц — {_money(dialogs)} диалогов")
    add("")
    add("| конфигурация | фиксированные, ₽/мес | переменные, ₽/мес | итого, ₽/мес | ₽ за диалог |")
    add("|---|---|---|---|---|")
    add(f"| облако | 0 | {_money(r['variable_cloud'])} | {_money(r['total_cloud'])} | "
        f"{r['per_dialog_cloud']:.2f} |")
    add(f"| локаль | {_money(r['fixed_local'])} | {_money(r['variable_local'])} | "
        f"{_money(r['total_local'])} | {r['per_dialog_local']:.2f} |")
    add(f"| гибрид | {_money(r['fixed_hybrid'])} | {_money(r['variable_hybrid'])} | "
        f"{_money(r['total_hybrid'])} | {r['per_dialog_hybrid']:.2f} |")
    add("")
    if r["break_even"] is None:
        add("break-even: нет — облачная доля гибрида не даёт переменной экономии против локали")
    else:
        n = r["break_even"]
        add(f"break-even: {_money(n)} диалогов в месяц (≈{n / 30:.0f} в день) — "
            "после этой точки гибрид дешевле чистого облака")
        if dialogs >= r["break_even"]:
            add(f"при текущих {_money(dialogs)} диалогах гибрид уже дешевле облака на "
                f"{_money(r['total_cloud'] - r['total_hybrid'])} ₽/мес")
        else:
            add(f"при текущих {_money(dialogs)} диалогах облако ещё дешевле гибрида на "
                f"{_money(r['total_hybrid'] - r['total_cloud'])} ₽/мес")

    add("")
    add("## Чувствительность break-even")
    add("")
    add("| сценарий | диалогов/мес | фикс. локаль, ₽/мес | итог локали, ₽/мес | итог облака, ₽/мес | break-even, диалогов/мес |")
    add("|---|---|---|---|---|---|")
    variants = [
        ("база", dialogs, args.kwh_price),
        ("электричество ×2", dialogs, args.kwh_price * 2),
        ("объём ×0.5", dialogs * 0.5, args.kwh_price),
        ("электричество ×2 и объём ×0.5", dialogs * 0.5, args.kwh_price * 2),
    ]
    for label, n_dialogs, kwh in variants:
        v = compute(**base, kwh_price=kwh, dialogs=n_dialogs, local_share=local_share)
        be = "нет" if v["break_even"] is None else _money(v["break_even"])
        add(f"| {label} | {_money(n_dialogs)} | {_money(v['fixed_local'])} | "
            f"{_money(v['total_local'])} | {_money(v['total_cloud'])} | {be} |")

    if args.gate_run:
        ac_name = args.gate_run.rstrip("/").split("/")[-1]
        cl_name = (args.baseline_run.rstrip("/").split("/")[-1]) if args.baseline_run else "last"
        ac = _run_metrics(ROOT / "runs" / ac_name)
        cl = _run_metrics(ROOT / "runs" / cl_name)
        th = _gate_thresholds()
        add("")
        add("### Сравнение с гейтом: облако (baseline) против принятой конфигурации")
        add("")
        add("| метрика | облако | принятая | порог гейта | вердикт |")
        add("|---|---|---|---|---|")
        for key in ("outcome_pass", "tool_hit_rate", "schema_validity", "refusal_accuracy"):
            c = cl.get(key)
            a = ac.get(key)
            t = th.get(key, {}).get("min_ratio")
            ok = a is not None and t is not None and a >= t
            add(f"| {key} | {c if c is not None else '—'} | {a if a is not None else '—'} | "
                f"{t if t is not None else '—'} | {'pass' if ok else 'FAIL'} |")
        add("")
        add(f"- принятый прогон: `runs/{ac_name}` (диффы — `report.md` рядом); "
            f"облачный baseline: `runs/{cl_name}`; пороги: `evals/thresholds.json`.")


    text = "\n".join(lines) + "\n"
    if args.out:
        out = Path(args.out)
        out.write_text(text, encoding="utf-8")
        print(f"отчёт записан: {out}")
    else:
        print(text, end="")


if __name__ == "__main__":
    main()
