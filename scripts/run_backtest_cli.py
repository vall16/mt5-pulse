#!/usr/bin/env python3
"""Lancia un backtest sul server via API e riporta il risultato.

Uso:
  backend\\venv\\Scripts\\python.exe scripts\\run_backtest_cli.py STRATEGIA [trader_id] [days]
Esempio:
  backend\\venv\\Scripts\\python.exe scripts\\run_backtest_cli.py AUTO_VOTE 1 30
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import paramiko

HOST = os.environ.get("MT5_DEPLOY_HOST", "192.168.1.183")
USER = os.environ.get("MT5_DEPLOY_USER", "vibe")
API = "http://127.0.0.1:8080"


def get_password() -> str:
    if os.environ.get("MT5_DEPLOY_PASSWORD"):
        return os.environ["MT5_DEPLOY_PASSWORD"]
    doc = Path(__file__).resolve().parent.parent / "LANCIO_REMOTO.md"
    if doc.exists():
        m = re.search(r"SSH su 183 \| `vibe` / `([^`]+)`", doc.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    return "vibe2025"


def main() -> None:
    if len(sys.argv) < 2:
        print("Uso: run_backtest_cli.py STRATEGIA [trader_id] [days]"); return
    strategy = sys.argv[1]
    trader_id = int(sys.argv[2]) if len(sys.argv) > 2 else None
    days = int(sys.argv[3]) if len(sys.argv) > 3 else 30
    pw = get_password()
    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(HOST, username=USER, password=pw, timeout=20)

    def sh(cmd: str) -> tuple[str, str]:
        _, stdout, stderr = c.exec_command(cmd, timeout=180)
        return stdout.read().decode(errors="replace"), stderr.read().decode(errors="replace")

    if trader_id is None:
        out, _ = sh('mysql -u trader -pvibe2025 trader_db -N -e "SELECT id, name FROM traders ORDER BY id" 2>/dev/null')
        lines = [l for l in out.strip().splitlines() if l.strip()]
        pick = None
        for l in lines:
            parts = l.split("\t")
            if len(parts) >= 2 and ("REALE" in parts[1].upper() or "XAU" in parts[1].upper()):
                pick = parts[0]; break
        if pick is None and lines:
            pick = lines[0].split("\t")[0]
        if pick is None:
            print("Nessun trader trovato"); c.close(); return
        trader_id = int(pick)
        print(f"-> uso trader_id={trader_id}")

    body = json.dumps({
        "strategy": strategy, "symbol": "XAUUSD", "days": days,
        "lot": 0.01, "balance": 10000.0, "trader_id": trader_id, "direction": "both",
    })
    out, err = sh(f"curl -s -X POST {API}/db/backtest -H 'Content-Type: application/json' -d '{body}'")
    print(f"POST /db/backtest [{strategy}] ->", out.strip(), err.strip())
    try:
        sid = json.loads(out)["session_id"]
    except Exception:
        print("Impossibile estrarre session_id"); c.close(); return
    print(f"session_id={sid}, attendo il completamento...")

    for i in range(180):
        time.sleep(2)
        out, _ = sh(f"curl -s {API}/db/backtest/{sid}")
        try:
            st = json.loads(out)
        except Exception:
            continue
        status = st.get("status")
        if i % 5 == 0:
            print(f"  [{i * 2}s] status={status} progress={st.get('progress')}% trades={st.get('trades_count')}")
        if status in ("done", "error", "cancelled"):
            print("STATO FINALE:", status)
            res = st.get("result") or {}
            if status == "done" and not res.get("error"):
                summ = res.get("summary") or {}
                keep = {k: summ.get(k) for k in
                        ("total_trades", "wins", "losses", "win_rate", "net_pnl",
                         "final_balance", "return_pct", "max_drawdown")}
                print("SUMMARY:", json.dumps(keep, ensure_ascii=False))
                print("NUM TRADE:", len(res.get("trades") or []))
            else:
                print("DETAIL:", json.dumps(st, ensure_ascii=False)[:2000])
            break
    c.close()


if __name__ == "__main__":
    main()
