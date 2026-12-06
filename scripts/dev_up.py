"""Запуск сервисов контура одной командой.

    python -m scripts.dev_up            # stand, pdp, guardrail, actions, api
    python -m scripts.dev_up api        # только api (с захватом LLM_CAPTURE_DIR)
    python -m scripts.dev_up actions    # только action-MCP

Почему не make: в этом окружении `make` наследует сторонний PYTHONPATH, и
`uvicorn actions.server:app` импортирует `actions.py` из библиотеки MCP
вместо пакета `actions/` — сервер отвечает 500 на любой токен. Здесь
каждый процесс запускается с чистым PYTHONPATH; для action-MCP в путь
добавлен каталог пакета. Порты и адреса берутся из core.config (.env).
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUN = ROOT / "runs" / "dev"


def _env(**extra: str) -> dict:
    clean = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    clean.update(extra)
    return clean


def _spawn(name: str, args: list[str], **extra: str) -> subprocess.Popen:
    RUN.mkdir(parents=True, exist_ok=True)
    handle = (RUN / f"{name}.log").open("ab")
    return subprocess.Popen(
        args, cwd=ROOT, env=_env(**extra), stdin=subprocess.DEVNULL,
        stdout=handle, stderr=subprocess.STDOUT, start_new_session=True,
    )


PY = sys.executable

SERVICES = {
    "stand": lambda: _spawn("stand", [PY, "stand.py"]),
    "pdp": lambda: _spawn("pdp", [PY, "-m", "pdp.service"]),
    "guardrail": lambda: _spawn("guardrail", [PY, "-m", "guardrail.service"]),
    "actions": lambda: _spawn(
        "actions",
        [PY, "-m", "uvicorn", "actions.server:app", "--host", "127.0.0.1",
         "--port", "8220", "--log-level", "warning"],
        PYTHONPATH=str(ROOT / "actions"),
    ),
    "api": lambda: _spawn(
        "api",
        [PY, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", "8000", "--log-level", "warning"],
        LLM_CAPTURE_DIR=str(ROOT / "data" / "finetune" / "capture"),
    ),
}


def main() -> int:
    wanted = sys.argv[1:] or list(SERVICES)
    unknown = [name for name in wanted if name not in SERVICES]
    if unknown:
        print(f"неизвестно: {unknown}; есть: {list(SERVICES)}")
        return 1
    for name in wanted:
        proc = SERVICES[name]()
        print(f"{name}: pid {proc.pid} → runs/dev/{name}.log")
        time.sleep(1)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
