# Local-first AI chat for a banking app

**English** · [Русский](README.ru.md)

[![hexlet-check](https://github.com/hoter/llm-developer-project-455/actions/workflows/hexlet-check.yml/badge.svg)](https://github.com/hoter/llm-developer-project-455/actions)

An agentic banking chatbot that can run on a local model, with the model layer treated as a product: measured, versioned, released and priced.

The project moves a ready-made cloud chatbot onto a self-hosted LLM and keeps both. A local llama.cpp server joins the provider pool; an eval battery with thresholds derived from the cloud baseline decides whether it is good enough. Releases are checksummed and reversible, a router sends only complex turns to the cloud after PII masking, the hybrid degrades honestly when a provider goes down, and the dialogue cost is computed from recorded calls with a break-even point.

Hexlet training project: https://ru.hexlet.io/programs/llm-developer

## Stack

- Python 3.12, FastAPI + uvicorn
- OpenAI Agents SDK (`openai-agents`) over an OpenAI-compatible client
- llama.cpp (`llama-server`) running Qwen3-4B Q4_K_M on CPU
- PostgreSQL with pgvector, MCP servers for tools and knowledge base
- Dogwood policy engine (PDP), PII anonymizer, guardrail service
- Postgres as the single source of truth for `llm_calls`, `tool_calls` and `audit_log`

## Quick start

Full instructions are in [`docs/README.md`](docs/README.md). You need Python 3.12,
Docker and `make`; the local model is a GGUF file kept out of git (see below).

```bash
git clone https://github.com/hoter/llm-developer-project-455.git
cd llm-developer-project-455
make infra          # postgres + pgvector
make setup          # .venv, dependencies, migrations, seed, local server
python tests/smoke.py
```

`make` picks `.venv/bin/python` (creating `.venv` in `make setup`) and copies
`.env.example` to `.env` when the file is missing. The cloud API key and the
path to the GGUF are set in `.env` (`LLM_CLOUD_*`, `LLM_LOCAL_MODEL_PATH`).
The model (Qwen3-4B Q4_K_M, ~2.5 GB) is not part of the repository: put it at
`models/qwen3-4b-q4km.gguf` and run `make local`.

## Usage

The app is five processes (stand, PDP, guardrail, action-MCP, backend):

```bash
make stand          # :8100   read-MCP, bank mocks, token issuer, web chat
make pdp            # :9100   Dogwood policies
make guardrail      # :8300   guardrail
make actions        # :8220   action-MCP
make api            # :8000   backend + orchestrator
python tests/smoke.py
```

Model layer and acceptance:

| command | what it does |
|---|---|
| `make eval` / `make gate` | run the eval battery into `runs/` and compare with `evals/thresholds.json` |
| `make scenarios` | dialogue matrix against the live chat |
| `make verify` | "is this the released version?" (sha256, model alias, smoke, version in `llm_calls`) |
| `make metrics` / `make tco` | cost from actual `llm_calls` and break-even volume |
| `make dataset` | fine-tuning dataset into `data/finetune/` |

## What was measured

The same 14-scenario battery on three configurations (see [`docs/economics.md`](docs/economics.md)
for the cost model and [`docs/benchmarks.md`](docs/benchmarks.md) for latency):

| configuration | quality | turn, s | ₽ per dialogue (TCO, 50k dialogues/month) |
|---|---|---|---|
| cloud `deepseek-flash` | 14/14 | ~6.7 | 0.39 |
| local Qwen3-4B (CPU) | 13/14 | ~79 | 0.09 |
| hybrid (router `rule`) | 14/14 | ~87 | 0.29 |

The hybrid sends read, knowledge-base and action turns to the local model and only
complex turns to the cloud, after PII masking. Break-even against pure cloud is
~6.2k dialogues per month. Every number here can be reproduced from the scripts and
the recorded calls, not taken from brochures.

## Documentation

- [`docs/README.md`](docs/README.md) - running the app, smoke groups, artifacts
- [`docs/acceptance.md`](docs/acceptance.md) - acceptance report: every checklist row with an artifact and two commands
- [`docs/economics.md`](docs/economics.md) - dialogue cost on three configurations, break-even and sensitivity
- [`docs/benchmarks.md`](docs/benchmarks.md) - TTFT p50/p95 and tokens/s of the local stack vs cloud
- [`docs/modes.md`](docs/modes.md) - hybrid routing and degradation contract
- [`docs/versions.md`](docs/versions.md) - released versions, tags and the runs that back them

Run history is in `runs/`, including red runs: they are evidence that the gate can fail.

---

<details>
<summary>Hexlet automated checks</summary>

Tests run on every commit. They are driven by `.github/workflows/hexlet-check.yml` -
do not delete or rename it, or the repository itself.

</details>

## About Hexlet

[Hexlet](https://ru.hexlet.io/) is a programming school: hands-on courses with mentors
and real projects that stay in your portfolio. This repository is one of them.
