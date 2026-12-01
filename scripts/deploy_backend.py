#!/usr/bin/env python3
"""Deploy mirato del backend: carica solo i file indicati via SFTP e riavvia
il servizio mt5pulse-backend. Utile per modifiche a un singolo file Python
senza ricostruire il frontend.

Uso:
  backend\\venv\\Scripts\\python.exe scripts\\deploy_backend.py backend/backtest.py
  backend\\venv\\Scripts\\python.exe scripts\\deploy_backend.py   # default: backend/backtest.py
"""
from __future__ import annotations

import os
import re
import sys
import time
from pathlib import Path

import paramiko

ROOT = Path(__file__).resolve().parent.parent
HOST = os.environ.get("MT5_DEPLOY_HOST", "192.168.1.183")
USER = os.environ.get("MT5_DEPLOY_USER", "vibe")
APP = os.environ.get("MT5_DEPLOY_APP", "/home/vibe/code/mt5-pulse")


def get_password() -> str:
    if os.environ.get("MT5_DEPLOY_PASSWORD"):
        return os.environ["MT5_DEPLOY_PASSWORD"]
    doc = ROOT / "LANCIO_REMOTO.md"
    if doc.exists():
        m = re.search(r"SSH su 183 \| `vibe` / `([^`]+)`", doc.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    raise SystemExit("Password SSH non trovata (LANCIO_REMOTO.md / MT5_DEPLOY_PASSWORD)")


def main() -> None:
    files = sys.argv[1:] or ["backend/backtest.py"]
    pw = get_password()
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(HOST, username=USER, password=pw, timeout=20)
    sftp = client.open_sftp()
    try:
        for f in files:
            local = ROOT / f
            if not local.exists():
                raise SystemExit(f"File locale mancante: {local}")
            remote = f"{APP}/{f.replace(os.sep, '/')}"
            print(f"==> Upload {f} -> {remote}", flush=True)
            sftp.put(str(local), remote)
    finally:
        sftp.close()

    def run(cmd: str, sudo: bool = False) -> str:
        full = f"sudo -S -p '' bash -c {chr(39)}{cmd}{chr(39)}" if sudo else cmd
        print(f"\n$ {cmd}", flush=True)
        stdin, stdout, stderr = client.exec_command(full, timeout=120)
        if sudo:
            stdin.write(pw + "\n")
            stdin.flush()
        out = stdout.read().decode(errors="replace")
        err = stderr.read().decode(errors="replace")
        if out.strip():
            print(out.strip(), flush=True)
        if err.strip():
            print(err.strip(), flush=True)
        return out

    run("systemctl restart mt5pulse-backend", sudo=True)
    ok = False
    for i in range(45):
        out = run("curl -fsS http://127.0.0.1:8080/ >/dev/null && echo HEALTHY || echo UNHEALTHY")
        if out.strip() == "HEALTHY":
            print(f"==> Backend HEALTHY dopo {i + 1}s", flush=True)
            ok = True
            break
        time.sleep(1)
    if not ok:
        print("!! Backend NON healthy dopo 45s (possibile falso negativo: verificare con journalctl)", flush=True)
    client.close()


if __name__ == "__main__":
    main()
