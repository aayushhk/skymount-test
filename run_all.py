"""Launch all Skymount services with a single cross-platform command.

Usage:
    python run_all.py
    python run_all.py --crm-fault timeout_after_save
    python run_all.py --provider stub
"""

from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from dotenv import load_dotenv


def _build_env(*, provider: str | None, crm_fault: str | None) -> dict[str, str]:
    load_dotenv(override=False)
    env = dict(os.environ)

    if provider:
        env["MODEL_PROVIDER"] = provider
    elif not env.get("MODEL_PROVIDER"):
        # Default to stub only when no Anthropic API key is configured.
        env["MODEL_PROVIDER"] = "anthropic" if env.get("ANTHROPIC_API_KEY") else "stub"

    if crm_fault:
        env["CRM_FAULT"] = crm_fault

    return env


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Start Mock CRM, Intake API, MCP HTTP server, and Streamlit UI."
    )
    parser.add_argument(
        "--provider",
        choices=["anthropic", "stub"],
        default=None,
        help="Override MODEL_PROVIDER (defaults to anthropic if ANTHROPIC_API_KEY is set, else stub).",
    )
    parser.add_argument(
        "--crm-fault",
        choices=["none", "error", "timeout_before_save", "timeout_after_save"],
        default=None,
        help="Override CRM_FAULT for the Mock CRM.",
    )
    parser.add_argument(
        "--no-crm",
        action="store_true",
        help="Skip starting Mock CRM (useful when running Mock CRM in its own terminal to toggle CRM_FAULT).",
    )
    args = parser.parse_args()

    env = _build_env(provider=args.provider, crm_fault=args.crm_fault)
    py = sys.executable
    root = Path(__file__).resolve().parent

    services: list[tuple[str, list[str], str]] = []
    if not args.no_crm:
        services.append(
            ("Mock CRM", [py, "-m", "src.mock_crm"], "http://127.0.0.1:8001/health")
        )
    services.extend(
        [
            ("Intake API", [py, "-m", "src.app"], "http://127.0.0.1:8000/"),
            ("MCP Server", [py, "-m", "src.mcp_server"], "http://127.0.0.1:8002/mcp"),
            (
                "Streamlit UI",
                [
                    py,
                    "-m",
                    "streamlit",
                    "run",
                    "streamlit_app.py",
                    "--server.headless",
                    "true",
                    "--server.port",
                    "8501",
                ],
                "http://localhost:8501",
            ),
        ]
    )

    procs: list[tuple[str, subprocess.Popen[bytes]]] = []

    def _shutdown(*_args: object) -> None:
        print("\nStopping all services...")
        for name, proc in reversed(procs):
            if proc.poll() is None:
                proc.terminate()
        for name, proc in reversed(procs):
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    print(
        f"Starting Skymount services (MODEL_PROVIDER={env.get('MODEL_PROVIDER')}, "
        f"CRM_FAULT={env.get('CRM_FAULT', 'none')})...\n"
    )
    for name, cmd, url in services:
        proc = subprocess.Popen(cmd, cwd=root, env=env)
        procs.append((name, proc))
        print(f"  [started] {name:<13} -> {url}")

    print("\nAll services running. Press Ctrl+C to stop everything.")
    try:
        while True:
            for name, proc in procs:
                code = proc.poll()
                if code is not None:
                    print(f"\nService '{name}' exited with code {code}. Shutting down others...")
                    _shutdown()
            time.sleep(0.5)
    except KeyboardInterrupt:
        _shutdown()


if __name__ == "__main__":
    main()
