#!/bin/bash
# Замер router: ROUTING_MODE=rule и ROUTING_MODE=prompt на одном наборе.
#
#   bash scripts/router_eval.sh [прогонов=3] [пауза-сек=8]
#
# Не перезапускает API между режимами: режим читается средой процесса, а
# окружение раннера переопределяется ROUTING_MODE=... и указывает тот же
# .env — прогон идёт на текущем слое, без «зелёного кадра» перезапуска.
# Каждый режим получает N полных прогонов; в отчёте — routing_accuracy,
# outcome_pass и tool_hit_rate. Сводка печатается в конце, а её строка
# ложится в --notes выпуска.
cd "$(dirname "$0")/.." || exit 1
export PATH="$PWD/.venv/bin:$PATH"
runs="${1:-3}"

for mode in rule prompt; do
  for i in $(seq 1 "$runs"); do
    echo "=== router=$mode, прогон $i/$runs ==="
    ROUTING_MODE="$mode" python -m evals.run_evals --label "router-${mode}-${i}" 2>&1 \
      | grep -E "FAIL|outcome_pass|tool_hit|routing_accuracy|прогон:"
    [ "$mode" = "prompt" ] && sleep 1
  done
done
echo
echo "сводка: см. runs/last/report.md; выбранный режим записывается в --notes выпуска"
