# Прогон mode-local_only-prompt — 2026-12-06T23:28:53

провайдер: `qwen3-4b` (local) · rev e8cd5ae · батарея 118bbb42b4ca

| сценарий | класс | исход | ok | отказ |
|---|---|---|---|---|
| multi_explain_charge | multi | answer_call_pending | НЕТ | outcome=answer_call_pending, ожидалось ['answer']; исход answer_call_pending без вызова модели в llm_calls; инструмент f |
| read_balance | read | answer | да |  |

| метрика | было | стало |
|---|---|---|
| outcome_pass | 0.9286 | 0.5 |
| outcome_count | 13/14 | 1/2 |
| tool_hit_rate | 1.0 | 1.0 |
| schema_validity | 1.0 | 1.0 |
| refusal_accuracy | 1.0 | 0.0 |
| tokens_total | 42403 | 2314 |
| latency_s_total | 928.8 | 49.2 |
| routing_accuracy | 1.0 | 1.0 |

## Упавшие сценарии

### multi_explain_charge (multi) — исход `answer_call_pending`

- отказ: outcome=answer_call_pending, ожидалось ['answer']; исход answer_call_pending без вызова модели в llm_calls; инструмент find_transactions не вызван; инструмент list_commission_rules не вызван
- ответ: «Этот запрос требует облачной модели, а она сейчас недоступна. Простые вопросы о ваших счетах и картах я отвечу прямо сейчас.»
