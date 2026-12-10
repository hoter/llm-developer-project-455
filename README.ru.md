# AI-чат банковского приложения на локальной модели

[English](README.md) · **Русский**

[![hexlet-check](https://github.com/hoter/llm-developer-project-455/actions/workflows/hexlet-check.yml/badge.svg)](https://github.com/hoter/llm-developer-project-455/actions)

Переведите готовый агентный чат банка с облачной модели на локальную и управляйте модельным слоем как продуктом. Вы подключите локальный сервер модели к пулу провайдеров и замерите его, соберёте eval-батарею с порогами от облачного baseline и доведёте локаль до зелёного гейта. Затем выпустите версию с чексуммой и откатом, добавите маршрутизацию запросов и маскирование персональных данных, соберёте гибрид с деградацией при отказе провайдера и посчитаете стоимость диалога и точку окупаемости.

Учебный проект Хекслета: https://ru.hexlet.io/programs/llm-developer


## Стек

- Python

## Установка

Подробно — в [`docs/README.md`](docs/README.md). Нужны Python 3.12, Docker
и `make`; локальная модель — GGUF вне git (см. ниже).

```bash
git clone https://github.com/hoter/llm-developer-project-455.git
cd llm-developer-project-455
make infra          # postgres + pgvector
make setup          # .venv, зависимости, миграции, seed, запуск локали
python tests/smoke.py
```

`make` сам выберет `.venv/bin/python` (или создаст `.venv` в `make setup`)
и скопирует `.env.example` в `.env`, если файла нет. Ключ облака и путь к
GGUF заполняются в `.env` (`LLM_CLOUD_*`, `LLM_LOCAL_MODEL_PATH`).
Модель (Qwen3-4B Q4_K_M, ~2,5 ГБ) не входит в репозиторий: положите
`models/qwen3-4b-q4km.gguf` и выполните `make local`.

## Использование

Контур — пять процессов (стенд, PDP, guardrail, action-MCP, backend):

```bash
make stand          # :8100   read-MCP, моки банка, issuer, веб-чат
make pdp            # :9100   права Dogwood
make guardrail      # :8300   guardrail
make actions        # :8220   action-MCP
make api            # :8000   backend + оркестратор
python tests/smoke.py
```

Модельный слой и приёмка:

| команда | что делает |
|---|---|
| `make eval` / `make gate` | батарея в `runs/` и сверка с `evals/thresholds.json` |
| `make scenarios` | матрица диалогов на живом чате |
| `make verify` | «та ли версия отвечает» (sha256, alias, smoke, версия в `llm_calls`) |
| `make metrics` / `make tco` | стоимость по факту `llm_calls` и break-even |
| `make dataset` | датасет дообучения в `data/finetune/` |

Документы: [`docs/README.md`](docs/README.md) (запуск),
[`docs/acceptance.md`](docs/acceptance.md) (приёмка),
[`docs/economics.md`](docs/economics.md) (стоимость),
[`docs/benchmarks.md`](docs/benchmarks.md) (замеры),
[`docs/versions.md`](docs/versions.md) (выпуски).


---

<details>
<summary>Автоматические тесты Хекслета</summary>

Тесты запускаются на каждый коммит. За запуск отвечает файл `.github/workflows/hexlet-check.yml` — не удаляйте и не переименовывайте ни его, ни репозиторий.

</details>

## О Хекслете

[Хекслет](https://ru.hexlet.io/) — школа программирования: авторские программы обучения с практикой, поддержкой наставников и реальными проектами, которые остаются в резюме. Этот репозиторий — один из таких проектов.
