# Таблица версий (выпуск)

Версия = git-тег = запись в `versions.json`; у каждой — прогон-доказательство
в `runs/`, а модель — файл + sha256 вне git (в `models/`).

| версия | состав | метрики прогона | статус |
|---|---|---|---|
| **v0.1** | облако: `deepseek-flash`, `LLM_PROVIDER_ORDER=cloud,local`, router off, промпты `contract` | `runs/2026-12-06_1726_run`: outcome 12/12, tool 1.0, schema 1.0, refusal 1.0 | baseline |
| **v0.2** | локаль: Qwen3-4B Q4_K_M (sha256 `7485fe6f…fdf5`), llama.cpp CPU, `--threads 12 -c 16384 --jinja --reasoning-budget 0 --context-shift --kv-unified`; `LLM_MAX_TOKENS=512`; **router=rule** | `runs/2026-12-06_1834_run`: outcome 14/14, tool 1.0, schema 1.0, refusal 1.0, routing 1.0 | stable |

## Router

| режим | батарея (14 сценариев) | пограничные (16 фраз) | латентность на фразу |
|---|---|---|---|
| rule | routing_accuracy 1.0 (прогоны `1800`–`1801`, `1832`–`1834`) | 16/16 | 0 мс, детерминирован |
| prompt | routing_accuracy 1.0 (прогоны `1802`–`1805`) | 16/16 | 0,9–2,0 с (guided.json_schema на локали) |

Выбор: **rule** — та же точность, бесплатно и объяснимо; prompt остаётся
включённым через `ROUTING_MODE=prompt` для сравнения. Route: simple_read,
kb, action → local; complex → cloud. Трек приклеивается к ходу (sticky по
trace_id), ход, который исполнил локальный агент, остаётся локальным до
конца — данные клиента не уходят в облако на редактора.

## Процедура

1. Коммит кода → `make eval` (зелёный прогон на текущем rev, в архиве
   хранятся и красные попытки — это история).
2. `python -m scripts.release vX --local --launch-args … --notes "router=rule …"`
   — тег, текущая версия, проверяемая ссылка на прогон.
3. Подъём → `make verify`: sha256 == versions.json, alias в `/v1/models`,
   smoke-батарея, `llm_calls.model_version == current`.
4. Откат: `python -m scripts.rollback vX` → переключение `current`, коммит,
   smoke-батарея подтверждает.

## Демонстрации (шаг 6)

- **Красный прогон блокирует выпуск:** `outcome_pass=0.25` в
  `runs/last/metrics.json` → `release.py v0.1` отказал: «гейт красный».
- **Чексумма ловит подмену:** к файлу GGUF добавлен байт → sha256
  `8ec140e3…` ≠ `7485fe6f…`, `check_version` красный; байт убран —
  снова зелёный.
- **Откат:** `rollback v0.1` при `HEAD 75b83c6` → `current=v0.1`,
  smoke-батарея зелёная; api `cloud,local`, `make verify` зелёный:
  `llm_calls: v0.1 через cloud`.

## Возврат на v0.2 после отката

`python -m scripts.rollback v0.2` → перезапуск api с `LLM_PROVIDER_ORDER=local,cloud`
и локальным сервером → `make verify`. Откат — обычный прогон: версия
считается выпущенной, пока `current` и прогон-доказательство сходятся.
