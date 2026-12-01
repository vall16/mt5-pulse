#!/usr/bin/env python3
"""Debug: replica fetch_data + run_backtest e stampa il traceback completo.

Uso (sul server, con il venv del backend):
  /home/vibe/venvs/mt5pulse/bin/python /home/vibe/code/mt5-pulse/backend/_debug_bt.py [STRATEGIA] [trader_id] [days]
"""
import sys
import traceback

sys.path.insert(0, "/home/vibe/code/mt5-pulse/backend")

from backtest import fetch_data, run_backtest, STRATEGIES  # noqa: E402

strategy_name = sys.argv[1] if len(sys.argv) > 1 else "AUTO_VOTE"
days = int(sys.argv[2]) if len(sys.argv) > 2 else 30
url = "http://192.168.1.180:8003"  # trader 1 (TRADER_REALE)
print("mt5_api_url:", url, "| strategy:", strategy_name, "| days:", days)

strategy = STRATEGIES[strategy_name]
dfs = fetch_data("XAUUSD", strategy, days, url)
for k, v in (dfs or {}).items():
    print(f"  df {k}: {None if v is None else len(v)} righe")

try:
    trades, bal = run_backtest(strategy, dfs, "XAUUSD", 0.01, 10000.0, verbose=False)
    print("OK -> trades:", len(trades), "| final_balance:", bal)
except Exception:
    print("=== TRACEBACK ===")
    traceback.print_exc()
