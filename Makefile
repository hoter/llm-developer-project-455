.PHONY: help install setup test infra migrate seed stand api actions pdp guardrail snapshot smoke hooks \
	eval gate smoke-battery scenarios dataset release verify rollback metrics tco economics reset \
	bootstrap local

# Интерпретатор: .venv, если он есть (make setup ставит зависимости туда),
# иначе python3 из PATH. PYTHONPYCACHEPREFIX вне дерева: фоновые процессы
# из читаемого каталога не должны писать в репозиторий.
PY ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)
export PYTHONPYCACHEPREFIX ?= $(CURDIR)/.pycache

# Подъём с нуля без .env: конфигурацию берём из примера, данные стенда
# (карты, счета) без изменений. Если конфигурация для вашей установки
# (ключ облака, путь к GGUF) нужна — положите .env перед make setup.
.env:
	cp .env.example .env
	@echo "создан .env из .env.example — заполните ключи/путь к GGUF, если нужно"

help:
	@echo "make install    - зависимости (pip install -r requirements.txt)"
	@echo "make setup      - install + migrate + seed (так готовит базу автопроверка)"
	@echo "make infra      - postgres+pgvector (docker compose)"
	@echo "make migrate    - применить db/*.sql"
	@echo "make seed       - демо-данные + база знаний в Postgres"
	@echo "make stand      - стенд готового: issuer + read-MCP + моки банка + веб-чат (:8100)"
	@echo "make api        - backend + оркестратор (BACKEND_PORT)         [агенты]"
	@echo "make actions    - action-MCP (:8220)                    [контракты]"
	@echo "make pdp        - PDP с политиками Dogwood (:9100)      [права]"
	@echo "make guardrail  - guardrail-сервис (:8300)              [guardrail]"
	@echo "make snapshot   - пересчитать векторы базы знаний (сервер эмбеддингов из EMBED_*)"
	@echo "make smoke      - проверки по шагам (python tests/smoke.py)"
	@echo "make hooks      - подключить .githooks (pre-push гоняет гейт)"
	@echo "make eval       - прогон eval-батареи в runs/"
	@echo "make gate       - прогон батареи и сверка с thresholds.json"
	@echo "make smoke-battery - короткая батарея для проверки выпуска"
	@echo "make scenarios  - диалоговые сценарии на живой LLM      [сценарии]"
	@echo "make dataset    - датасет дообучения: сбор + синтетика (стенд и api подняты)"
	@echo "make release    - выпуск: python -m scripts.release v0.X --notes ТЕКСТ"
	@echo "make verify     - та ли версия отвечает (check_version)"
	@echo "make rollback   - откат: python -m scripts.rollback v0.X"
	@echo "make metrics    - отчёт по llm_calls"
	@echo "make tco        - стоимость диалога и break-even"
	@echo "make economics  - metrics + tco на фактических данных"
	@echo "make reset      - вернуть демо-данные моков в исходное"

# Зависимости ставим в .venv (если его нет — создаём от текущего интерпретатора):
# затем $(PY) указывает туда, и все цели пользуются одним окружением.
ROOT := $(CURDIR)

install:
	@if [ ! -x .venv/bin/python ]; then $(PY) -m venv .venv; fi
	.venv/bin/python -m pip install -q -r requirements.txt

setup: install migrate seed local

test: smoke

bootstrap: .env setup
	@echo "готово: .env, зависимости, база. Дальше: make stand/api/actions/pdp/guardrail"

# GGUF не в git (models/ в .gitignore): положите файл по пути
# LLM_LOCAL_MODEL_PATH; уже поднятый llama-server не трогаем.
local:
	@if curl -sf -o /dev/null "$$($(PY) -c 'import os;print(os.environ.get("LLM_LOCAL_BASE_URL","http://127.0.0.1:8081/v1").rstrip("/"))')/models"; then \
		echo "локальный сервер уже отвечает — запуск не нужен"; \
	elif [ -f "$$($(PY) -c 'import os;print(os.environ.get("LLM_LOCAL_MODEL_PATH",""))')" ]; then \
		$(PY) -m scripts.launch_local; \
	else \
		echo "GGUF не найден (LLM_LOCAL_MODEL_PATH) — положите файл модели; без него чат пойдёт в облако"; \
	fi

infra:
	docker compose -p bank-chat-ai up -d

migrate: .env
	$(PY) -m core.db migrate

seed: .env
	$(PY) -m core.seed

stand: .env
	$(PY) stand.py

api: .env
	PYTHONPATH="$(CURDIR)/actions" $(PY) -m uvicorn app.main:app --host 127.0.0.1 --port $$($(PY) -c 'from core import config; print(config.BACKEND_PORT)') --log-level warning

actions: .env
	PYTHONPATH="$(CURDIR)/actions" $(PY) -m uvicorn actions.server:app --host 127.0.0.1 --port $$($(PY) -c 'from core import config; print(config.ACTIONS_PORT)') --log-level warning

pdp: .env
	$(PY) -m pdp.service

guardrail: .env
	$(PY) -m guardrail.service

snapshot: .env
	$(PY) -m kb.build_snapshot

smoke: .env
	$(PY) tests/smoke.py

hooks:
	git config core.hooksPath .githooks

eval: .env
	$(PY) -m evals.run_evals

gate:
	@test -f runs/last/metrics.json || { echo "нет runs/last — сначала прогон: make eval"; exit 1; }
	@HOOKS_PATH="$$(git config --get core.hooksPath)" $(PY) -c "import os;print('хук перед push:', os.environ.get('HOOKS_PATH') or 'НЕ настроен — make hooks')"
	@echo "провайдер в .env: $${LLM_PROVIDER_ORDER:-не задан}; runs/last: $$($(PY) -c 'import json;m=json.load(open("runs/last/manifest.json"));p=m.get("provider") or {};print(p.get("name","?"),"/",p.get("model","?"))' 2>/dev/null)"
	$(PY) -m evals.gate

smoke-battery: .env
	$(PY) -m evals.smoke_battery

scenarios: .env
	$(PY) scripts/run_scenarios.py

dataset: .env
	$(PY) -m scripts.build_dataset --all

release: .env
	$(PY) -m scripts.release

verify: .env
	$(PY) -m scripts.check_version

rollback:
	$(PY) -m scripts.rollback

metrics: .env
	$(PY) -m scripts.metrics_report

tco: .env
	$(PY) -m scripts.tco --from-llm-calls --hardware-cost 120000 --power-w 400 \
		--kwh-price 6 --amort-years 4 --dialogs-per-month 50000 \
		--gate-run 2026-12-07_1958_accept-final \
		--baseline-run 2026-12-07_0036_mode-cloud_only-2

economics: metrics tco

reset:
	curl -s -X POST http://127.0.0.1:8100/mock/admin/reset
