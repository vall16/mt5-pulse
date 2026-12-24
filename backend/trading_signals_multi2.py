# --- STATO MULTI-SESSIONE (REFACTORED: STRATEGY PATTERN) ---
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
import os
import re
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from pydantic import BaseModel
from dotenv import load_dotenv
from fastapi import APIRouter
from logger import log as global_log, logs
from db import get_trader, get_connection
from models import Trader
from indicators.ta import (
    compute_ema, compute_rsi, compute_macd, compute_atr,
    compute_bollinger, compute_hma, compute_adx,
    compute_ichimoku, compute_rolling_percentile
)
import pandas as pd
import requests
import adaptive_routes
from news_filter import news_filter
from super_adaptive_core import (
    AdaptiveParams, compute_adaptive_indicators, compute_score,
    effective_params, dynamic_sl_tp, size_multiplier, risk_based_lot,
    score_history_update, hysteresis_ok, trigger_register, trigger_fresh,
    entry_regime_ok,
)

# ─────────────────────── GLOBAL STATE ───────────────────────

sessions = {}
sessions_lock = threading.Lock()
router = APIRouter()

load_dotenv()
HOST = os.getenv("API_HOST", "localhost")
PORT = int(os.getenv("API_PORT", 8080))
BASE_URL = f"http://{HOST}:{PORT}"


# ─────────────────────── HELPERS ───────────────────────

def get_data(symbol, timeframe, n_candles, agent_url):
    url = f"{agent_url}/get_rates"
    payload = {"symbol": symbol, "timeframe": timeframe, "n_candles": n_candles}
    try:
        resp = requests.post(url, json=payload, timeout=30)
        if resp.status_code != 200:
            return None
        data = resp.json()
        rates = data.get("rates", [])
        if not rates:
            return None
        df = pd.DataFrame(rates)
        if "time" not in df.columns:
            return None
        df['time'] = pd.to_datetime(df['time'], unit='s')
        return df
    except Exception:
        return None


def fetch_account_equity(slave_url: str):
    """Equity dell'account slave, usata solo dal sizing di SUPER_ADAPTIVE."""
    try:
        resp = requests.get(f"{slave_url}/server_status", timeout=3)
        if resp.status_code != 200:
            return None
        account = (resp.json() or {}).get("account") or {}
        equity = account.get("equity")
        return float(equity) if equity is not None else None
    except Exception:
        return None


def now_str() -> str:
    return datetime.now(ZoneInfo("Europe/Rome")).strftime("%Y-%m-%d %H:%M:%S")


def is_market_open(symbol: str) -> bool:
    now = datetime.now(ZoneInfo("Europe/Rome"))
    weekday = now.isoweekday()
    hour = now.hour

    # Saturday (6) sempre chiuso
    if weekday == 6:
        return False

    # Sunday (7) chiuso fino alle 23:00 Rome time (forex open)
    if weekday == 7 and hour < 23:
        return False

    return True


def is_night_time() -> bool:
    now = datetime.now(ZoneInfo("Europe/Rome"))
    hour = now.hour
    # Notte/Asia: 00:00 - 08:00 Rome time (bassa liquidità, spread largo)
    return 0 <= hour < 8


def get_current_session() -> str:
    now = datetime.now(ZoneInfo("Europe/Rome"))
    h, m = now.hour, now.minute
    if 1 <= h < 9:
        return "ASIA"
    elif 9 <= h < 14:
        return "LONDON"
    elif 14 <= h < 17 or (h == 17 and m < 30):
        return "NY-LON"
    elif (h == 17 and m >= 30) or 18 <= h < 22:
        return "NY"
    else:
        return "OFF"


def fetch_closed_deals_profit(slave_url: str, symbol: str, days: int = 30) -> dict:
    """
    Recupera dall'history MT5 il profit reale dei trade chiusi.
    Ritorna {position_id: profit} per i deal di chiusura (entry=1) del simbolo.
    """
    try:
        resp = requests.get(f"{slave_url}/history", params={"days": days}, timeout=15)
        if resp.status_code != 200:
            return {}
        deals = resp.json().get("deals", [])
    except Exception:
        return {}

    profit_map = {}
    for d in deals:
        if d.get("symbol") != symbol:
            continue
        if d.get("entry") != 1:  # 1 = out (chiusura)
            continue
        if d.get("type") not in (0, 1):  # solo BUY/SELL
            continue
        pos_id = d.get("position_id")
        if pos_id:
            profit_map[pos_id] = float(d.get("profit", 0))
    return profit_map


def compute_atr_m5(df_m5: pd.DataFrame) -> float:
    """ATR(14) su M5, candela chiusa (iloc[-2])."""
    prev_close = df_m5["close"].shift(1)
    tr = pd.concat([
        df_m5["high"] - df_m5["low"],
        (df_m5["high"] - prev_close).abs(),
        (df_m5["low"] - prev_close).abs()
    ], axis=1).max(axis=1)
    return tr.rolling(14).mean().iloc[-2]


# ─────────────────────── SEND ORDER (unified) ───────────────────────

def send_order(trader_id: int, direction: str, volume=None, volume_multiplier=None):
    """Invia l'ordine. I due parametri volume sono usati solo da SUPER_ADAPTIVE."""
    with sessions_lock:
        if trader_id not in sessions:
            return
        session = sessions[trader_id]
        trader = session["trader"]
        trader_data = session["trader_data"]
        effective_sl = session.get("effective_sl")
        effective_tp = session.get("effective_tp")

    symbol = trader.selected_symbol
    slave_url = f"http://{trader_data['slave_ip']}:{trader_data['slave_port']}"

    try:
        info_resp = requests.get(f"{slave_url}/symbol_info/{symbol}", timeout=10)
        tick_resp = requests.get(f"{slave_url}/symbol_tick/{symbol}", timeout=10)
        if info_resp.status_code != 200 or tick_resp.status_code != 200:
            log(trader_id, f"Impossibile recuperare dati dallo slave")
            return
        sym_info = info_resp.json()
        tick = tick_resp.json()
    except Exception as e:
        log(trader_id, f"Errore connessione slave: {e}")
        return

    pip_value = float(sym_info.get("point", 0.00001))
    use_signal_sl_tp = getattr(trader, 'use_signal_sl_tp', False)
    log(trader_id, f"🔍 use_signal_sl_tp={use_signal_sl_tp} | trader.sl={trader.sl} | trader.tp={trader.tp} | effective_sl={effective_sl} | effective_tp={effective_tp}")

    if use_signal_sl_tp:
        sl_points = trader.sl
        tp_points = trader.tp
    else:
        sl_points = effective_sl if effective_sl is not None else trader.sl

    use_profit_tp = getattr(trader, 'use_profit_tp', False)
    profit_tp_value = getattr(trader, 'profit_tp_value', None)
    profit_tp_single = getattr(trader, 'profit_tp_single_trade', False)
    profit_mode = bool(use_profit_tp and profit_tp_value and profit_tp_value > 0)
    if profit_mode:
        tp_points = None
        # Modalità single trade: nessun SL hard, la posizione si chiude
        # soltanto quando il polling raggiunge il profit target in $.
        if profit_tp_single:
            sl_points = None
    elif not use_signal_sl_tp:
        tp_points = effective_tp if effective_tp is not None else trader.tp

    if direction == "buy":
        price = tick["ask"]
        sl_value = price - (float(sl_points) * pip_value) if sl_points and sl_points > 0 else None
        tp_value = price + (float(tp_points) * pip_value) if tp_points and tp_points > 0 else None
    else:
        price = tick["bid"]
        sl_value = price + (float(sl_points) * pip_value) if sl_points and sl_points > 0 else None
        tp_value = price - (float(tp_points) * pip_value) if tp_points and tp_points > 0 else None

    # Volume: per tutti i segnali esistenti resta esattamente trader.fix_lot.
    # Solo SUPER_ADAPTIVE passa volume e/o volume_multiplier.
    adaptive_volume = volume is not None or volume_multiplier is not None
    if adaptive_volume:
        volume_value = trader.fix_lot if volume is None else volume
        if volume_multiplier is not None and volume_value is not None:
            volume_value = round(float(volume_value) * float(volume_multiplier), 2)
        if volume_value is not None:
            volume_value = max(0.01, min(float(volume_value), 100.0))
        vol_log = f", VOL={volume_value}"
    else:
        volume_value = trader.fix_lot
        vol_log = ""

    log(trader_id, f"📐 {trader.name} {direction.upper()}: SL={sl_points}pts ({sl_value}), TP={tp_points}pts ({tp_value}){vol_log}")

    payload = {
        "trader_id": trader_id,
        "order_type": direction,
        "volume": volume_value,
        "symbol": symbol,
        "sl": sl_value,
        "tp": tp_value,
        "broker": trader.broker,
    }

    try:
        resp = requests.post(
            f"{BASE_URL}/db/traders/{trader_id}/open_order_on_slave",
            json=payload, timeout=75
        )
        log(trader_id, f"📥 {trader.name} {direction.upper()} Response: {resp.text}")
    except Exception as e:
        log(trader_id, f"Errore invio ordine: {e}")


def close_slave_position(trader_id: int):
    with sessions_lock:
        if trader_id not in sessions:
            return
        trader = sessions[trader_id]["trader"]

    payload = {"symbol": trader.selected_symbol, "trader_id": trader_id}
    try:
        resp = requests.post(
            f"{BASE_URL}/db/traders/{trader_id}/close_order_on_slave",
            json=payload, timeout=75
        )
        log(trader_id, f"📥 {trader.name} CLOSE Response: {resp.text}")
    except Exception as e:
        log(trader_id, f"Errore chiusura: {e}")


def send_order_symbol(trader_id: int, symbol: str, direction: str,
                      sl_points=None, tp_points=None, volume=None):
    """Invia un ordine su un simbolo esplicito (usato da MULTI_AI).
    sl_points/tp_points in punti; volume opzionale (default trader.fix_lot)."""
    with sessions_lock:
        if trader_id not in sessions:
            return
        trader = sessions[trader_id]["trader"]
        trader_data = sessions[trader_id]["trader_data"]

    slave_url = f"http://{trader_data['slave_ip']}:{trader_data['slave_port']}"
    try:
        info_resp = requests.get(f"{slave_url}/symbol_info/{symbol}", timeout=10)
        tick_resp = requests.get(f"{slave_url}/symbol_tick/{symbol}", timeout=10)
        if info_resp.status_code != 200 or tick_resp.status_code != 200:
            log(trader_id, f"Impossibile recuperare dati dallo slave per {symbol}")
            return
        sym_info = info_resp.json()
        tick = tick_resp.json()
    except Exception as e:
        log(trader_id, f"Errore connessione slave per {symbol}: {e}")
        return

    pip_value = float(sym_info.get("point", 0.00001))
    if direction == "buy":
        price = tick["ask"]
        sl_value = price - (float(sl_points) * pip_value) if sl_points and sl_points > 0 else None
        tp_value = price + (float(tp_points) * pip_value) if tp_points and tp_points > 0 else None
    else:
        price = tick["bid"]
        sl_value = price + (float(sl_points) * pip_value) if sl_points and sl_points > 0 else None
        tp_value = price - (float(tp_points) * pip_value) if tp_points and tp_points > 0 else None

    volume_value = volume if volume is not None else trader.fix_lot
    if volume_value is not None:
        volume_value = max(0.01, min(float(volume_value), 100.0))

    log(trader_id, f"📐 {trader.name} {direction.upper()} {symbol}: SL={sl_points}pts ({sl_value}), TP={tp_points}pts ({tp_value})")

    payload = {
        "trader_id": trader_id,
        "order_type": direction,
        "volume": volume_value,
        "symbol": symbol,
        "sl": sl_value,
        "tp": tp_value,
        "broker": trader.broker,
    }
    try:
        resp = requests.post(
            f"{BASE_URL}/db/traders/{trader_id}/open_order_on_slave",
            json=payload, timeout=75
        )
        log(trader_id, f"📥 {trader.name} {direction.upper()} {symbol} Response: {resp.text}")
    except Exception as e:
        log(trader_id, f"Errore invio ordine {symbol}: {e}")


def close_position_symbol(trader_id: int, symbol: str):
    """Chiude la posizione aperta su un simbolo esplicito (usato da MULTI_AI)."""
    payload = {"symbol": symbol, "trader_id": trader_id}
    try:
        resp = requests.post(
            f"{BASE_URL}/db/traders/{trader_id}/close_order_on_slave",
            json=payload, timeout=75
        )
        log(trader_id, f"📥 {symbol} CLOSE Response: {resp.text}")
    except Exception as e:
        log(trader_id, f"Errore chiusura {symbol}: {e}")


def _parse_llm_json(content: str):
    """Estrae un JSON da una risposta LLM (anche dentro blocchi ```json)."""
    if not content:
        return None
    content = content.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", content, re.DOTALL)
    if fence:
        content = fence.group(1)
    start, end = content.find("{"), content.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        return json.loads(content[start:end + 1])
    except Exception:
        return None


# ─────────────────────── PER-TRADER LOG ───────────────────────

def log(trader_id: int, msg: str):
    ts = datetime.now(ZoneInfo("Europe/Rome")).strftime("%H:%M:%S")
    with sessions_lock:
        session = sessions.get(trader_id)
        trader_name = session["trader"].name if session and session.get("trader") else None
    # /trade/logs?trader=<nome> filtra per nome: senza il nome l'ordine non appare nella UI
    line = msg
    if trader_name and trader_name not in msg:
        line = f"{msg} | {trader_name}"
    global_log(line)
    with sessions_lock:
        if trader_id in sessions:
            sessions[trader_id].setdefault("logs", []).append(f"[{ts}] {line}")


# ─────────────────────── REGIME DI VOLATILITÀ ───────────────────────

REGIME_WINDOW = 192  # finestra percentile ATR M15 (~2 giorni)


def compute_regime(atr_m15_pct, trend_score=None, is_spike=False):
    """Classifica lo stato di volatilità: RANGE | NORMAL | TREND | NEWS.
    TREND richiede ATR alto E direzione reale (EMA50 M15 in movimento)."""
    if is_spike or atr_m15_pct > 0.90:
        return "NEWS"
    if atr_m15_pct is None or pd.isna(atr_m15_pct):
        return "NORMAL"
    if atr_m15_pct > 0.60 and trend_score is not None and abs(trend_score) > 0.35:
        return "TREND"
    if atr_m15_pct > 0.25:
        return "NORMAL"
    return "RANGE"


def regime_ok(regime: str) -> bool:
    return regime in ("TREND", "NORMAL", "NEWS")


# ─────────────────────── STRATEGY BASE CLASS ───────────────────────

class Indicators:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


class SignalStrategy:
    name = "BASE"
    requires_m1 = False
    requires_m5 = True
    requires_m15 = False
    requires_h1 = False

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None) -> Indicators:
        raise NotImplementedError

    def buy_condition(self, ind: Indicators) -> bool:
        raise NotImplementedError

    def sell_condition(self, ind: Indicators) -> bool:
        raise NotImplementedError

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return has_sell

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return has_buy

    def on_hold_action(self, ind: Indicators, has_buy: bool, has_sell: bool, prev_signal: str):
        return None

    def get_dynamic_sl_tp(self, ind: Indicators):
        return None, None

    def get_log_details(self, ind: Indicators) -> str:
        return ""

    def get_log_header(self, ind: Indicators) -> str:
        details = self.get_log_details(ind)
        d = f" {details}" if details else ""
        return f"S-I-G-N-A-L [{self.name}] | {d}".strip()

    def get_hold_details(self, ind: Indicators) -> str:
        # Righe HOLD: niente SL/TP (hanno senso solo quando si apre un trade)
        return re.sub(r"\s*SL:\d+ TP:\d+", "", self.get_log_details(ind))

    def run(self, trader_id: int):
        with sessions_lock:
            if trader_id not in sessions:
                return
            session = sessions[trader_id]
            trader = session["trader"]
            trader_data = session["trader_data"]
            prev_signal = session.get("prev_signal", "HOLD")

        slave_url = f"http://{trader_data['slave_ip']}:{trader_data['slave_port']}"
        symbol = trader.selected_symbol
        now = now_str()

        # ── skip duplicato M1 ──
        if self.requires_m1 and not getattr(self, "live_candle", False):
            current_ts = datetime.now().replace(second=0, microsecond=0)
            if session.get("last_processed_m1") == current_ts:
                return
            session["last_processed_m1"] = current_ts

        # ── mercato aperto? ──
        if not is_market_open(symbol):
            if not session.get("market_closed_logged"):
                log(trader_id, f"⏸ Mercato chiuso (weekend) per {symbol}")
                session["market_closed_logged"] = True
            return
        else:
            session["market_closed_logged"] = False

        # ── blocco notturno ──
        block_night = getattr(trader, 'block_night_trading', False)
        if block_night and is_night_time():
            log(trader_id, f"🌙 Blocco notturno attivo — trading sospeso (00:00-08:00)")
            return

        # ── filtro sessioni ──
        sessions_filter = getattr(trader, 'sessions_filter', None)
        if sessions_filter:
            allowed = [s.strip() for s in sessions_filter.split(",") if s.strip()]
            current = get_current_session()
            if allowed and current not in allowed:
                log(trader_id, f"⏸ Sessione {current} non permessa — trading saltato")
                return

        # ── news filter (disattivato temporaneamente) ──
        # blocked, reason = news_filter.is_blocked(symbol)
        # if blocked:
        #     log(trader_id, f"📰 News filter: {reason} — trading saltato")
        #     return

        # ── fetch dati (parallelo) ──
        fetch_tasks = {}
        if self.requires_m1:
            fetch_tasks['m1'] = (symbol, 1, 100, slave_url)
        if self.requires_m5:
            fetch_tasks['m5'] = (symbol, 5, 100, slave_url)
        if self.requires_m15:
            fetch_tasks['m15'] = (symbol, 15, 300, slave_url)
        if self.requires_h1:
            fetch_tasks['h1'] = (symbol, 16385, 120, slave_url)

        fetch_results = {}
        if fetch_tasks:
            with ThreadPoolExecutor(max_workers=len(fetch_tasks)) as pool:
                futures = {k: pool.submit(get_data, *args) for k, args in fetch_tasks.items()}
                for k, f in futures.items():
                    fetch_results[k] = f.result()

        df_m1 = fetch_results.get('m1')
        df_m5 = fetch_results.get('m5')
        df_m15 = fetch_results.get('m15')
        df_h1 = fetch_results.get('h1')

        missing = []
        if self.requires_m1 and (df_m1 is None or df_m1.empty):
            missing.append("M1")
        if self.requires_m5 and (df_m5 is None or df_m5.empty):
            missing.append("M5")
        if self.requires_m15 and (df_m15 is None or df_m15.empty):
            missing.append("M15")
        if self.requires_h1 and (df_h1 is None or df_h1.empty):
            missing.append("H1")
        if missing:
            # Warning throttled (1/60s): senza questo un slave down resta invisibile
            # (get_data fallisce in silenzio e il ciclo viene saltato senza log).
            now_ts = time.time()
            if now_ts - session.get("last_data_warn_ts", 0) >= 60:
                log(trader_id, f"⚠️ Dati non disponibili da {slave_url} ({', '.join(missing)}) — slave MT5 offline? ciclo saltato")
                session["last_data_warn_ts"] = now_ts
            return

        # ── Profit TP (close at profit): check anticipato, vale anche in attesa H1 ──
        # Deve correre PRIMA del return H1, altrimenti su strategie H1 (es. ICHIMOKU)
        # verrebbe saltato per tutta la durata della candela.
        use_profit_tp = getattr(trader, 'use_profit_tp', False)
        profit_tp_value = getattr(trader, 'profit_tp_value', None)
        profit_tp_single = getattr(trader, 'profit_tp_single_trade', False)
        profit_mode = bool(use_profit_tp and profit_tp_value and profit_tp_value > 0)
        # Single trade: un solo trade aperto, senza SL/TP, chiuso solo dal profit.
        single_trade = profit_mode and profit_tp_single
        if profit_mode:
            try:
                resp = requests.get(f"{slave_url}/positions", timeout=5)
                if resp.status_code == 200:
                    for p in resp.json():
                        if p["symbol"] == symbol and p.get("profit", 0) >= profit_tp_value:
                            log(trader_id, f"💰 Profit TP {profit_tp_value}$ raggiunto per {symbol} (profit: {p['profit']:.2f})")
                            close_slave_position(trader_id)
                            return
            except Exception:
                pass

        # ── skip H1 se candela non ancora chiusa ──
        if self.requires_h1:
            latest_h1_ts = df_h1["time"].iloc[-1]
            if session.get("last_processed_h1") == latest_h1_ts:
                skip_count = session.get("h1_skip_count", 0) + 1
                session["h1_skip_count"] = skip_count
                if skip_count % 5 == 0:
                    log(trader_id, f"⏳ In attesa della prossima candela H1...")
                return
            session["last_processed_h1"] = latest_h1_ts
            session["h1_skip_count"] = 0

        # ── indicatori ──
        ind = self.compute_indicators(df_m1, df_m5, df_m15, df_h1=df_h1)

        # ── Volatility targeting: scala il lot inversamente all'ATR corrente ──
        if getattr(trader, 'use_vol_targeting', False):
            atr_now = getattr(ind, 'atr_m5', None) or getattr(ind, 'atr_m5_val', None) or getattr(ind, 'atr_m1', None)
            df_atr = df_m5 if (getattr(ind, 'atr_m5', None) or getattr(ind, 'atr_m5_val', None)) and df_m5 is not None else df_m1
            if atr_now and atr_now > 0 and df_atr is not None and len(df_atr) >= 20:
                atr_series = compute_atr(df_atr)
                atr_avg = atr_series.rolling(20).mean().iloc[-2]
                if atr_avg and atr_avg > 0:
                    vol_factor = atr_avg / atr_now
                    ind._volume_multiplier = max(0.25, min(1.5, vol_factor))

        # ── SUPER_ADAPTIVE: contesto per-trader (sessione/regime/agente/sizing) ──
        if getattr(self, "backtest_custom_indicators", False):
            agent = adaptive_routes.get_agent(trader_id)
            with sessions_lock:
                state = session.setdefault("strategy_state", {})
                equity_cache = session.get("_adaptive_equity_cache")
            equity = None
            if getattr(self, "needs_account_equity", False):
                now_ts = time.time()
                if equity_cache and now_ts - equity_cache.get("ts", 0) < 300:
                    equity = equity_cache.get("value")
                else:
                    equity = fetch_account_equity(slave_url)
                    with sessions_lock:
                        session["_adaptive_equity_cache"] = {"ts": now_ts, "value": equity}
            self.prepare_signal_context(
                ind, get_current_session(), state,
                agent.get_params() if agent else None, equity,
            )

        # ── SL/TP dinamico ──
        effective_sl, effective_tp = self.get_dynamic_sl_tp(ind)

        # ── adaptive override: se agent attivo, usa i suoi parametri ──
        # SUPER_ADAPTIVE gestisce l'agente dentro prepare_signal_context:
        # il flag evita la doppia applicazione.
        agent = adaptive_routes.get_agent(trader_id)
        if agent and ind.atr_m5_val > 0 and not getattr(ind, "adaptive_override_managed", False):
            p = agent.get_params()
            adaptive_sl = int(ind.atr_m5_val * p["sl_atr_factor"] * 100)
            adaptive_tp = int(ind.atr_m5_val * p["tp_atr_factor"] * 100)
            adaptive_sl = max(500, min(adaptive_sl, 2000))
            adaptive_tp = max(adaptive_sl + 100, min(adaptive_tp, 3000))
            effective_sl = adaptive_sl
            effective_tp = adaptive_tp

        with sessions_lock:
            if trader_id in sessions:
                sessions[trader_id]["effective_sl"] = effective_sl
                sessions[trader_id]["effective_tp"] = effective_tp

        # ── posizioni slave ──
        try:
            resp = requests.get(f"{slave_url}/positions", timeout=5)
            if resp.status_code != 200:
                log(trader_id, f"Slave non risponde")
                return
            positions = resp.json()
        except Exception as e:
            log(trader_id, f"Slave non raggiungibile: {e}")
            return

        # ── adaptive agent: rileva trade chiusi ──
        agent = adaptive_routes.get_agent(trader_id)
        if agent:
            closed = agent.detect_closed_trades(positions)
            if closed:
                profit_map = fetch_closed_deals_profit(slave_url, symbol)
                for c in closed:
                    # profit reale letto dall'history MT5 (entry=out), 0 se non trovato
                    real_pnl = profit_map.get(c.get("ticket"), 0.0)
                    # Telemetria score/config solo per SUPER_ADAPTIVE: gli altri
                    # segnali mantengono la chiamata storica a 4 argomenti.
                    telemetry = {}
                    if getattr(ind, "adaptive_override_managed", False):
                        telemetry = {
                            "session": get_current_session(),
                            "score": session.get("last_signal_score"),
                            "config_version": session.get("last_signal_config"),
                            "direction": session.get("last_signal_direction"),
                        }
                    # SUPER e tutti gli altri segnali: sessione vuota come prima.
                    agent.on_trade_closed(
                        real_pnl,
                        ind.atr_m5_val if hasattr(ind, 'atr_m5_val') else 0,
                        telemetry.get("session", "") if telemetry else "",
                        c.get("ticket"),
                        **{k: v for k, v in telemetry.items() if k != "session"},
                    )
                    log(trader_id, f"🧬 Adaptive: trade chiuso rilevato ticket={c.get('ticket')} pnl={real_pnl:.2f}")
            if agent.should_analyze():
                new_params = agent.adjust()
                log(trader_id, f"🧬 Adaptive: params aggiornati → SL={new_params['sl_atr_factor']} TP={new_params['tp_atr_factor']}")

        has_buy = any(p["symbol"] == symbol and p["type"] == 0 for p in positions)
        has_sell = any(p["symbol"] == symbol and p["type"] == 1 for p in positions)

        # ── Position age tracking (per time-based exit) ──
        if has_buy or has_sell:
            if session.get("position_open_time") is None:
                session["position_open_time"] = datetime.now()
            ind.position_age_seconds = (datetime.now() - session["position_open_time"]).total_seconds()
        else:
            session["position_open_time"] = None
            ind.position_age_seconds = 0

        # ── direction filter ──
        direction_filter = getattr(trader, 'direction_filter', 'both')

        # ── SL/TP effettivi per il log ──
        use_signal_sl_tp = getattr(trader, 'use_signal_sl_tp', False)
        if single_trade:
            ind._final_sl = 0
            ind._final_tp = 0
        elif use_signal_sl_tp:
            ind._final_sl = int(trader.sl) if trader.sl else 0
            ind._final_tp = int(trader.tp) if trader.tp else 0
        else:
            ind._final_sl = effective_sl if effective_sl is not None else (int(trader.sl) if trader.sl else 0)
            ind._final_tp = effective_tp if effective_tp is not None else (int(trader.tp) if trader.tp else 0)

        # ── decisione ──
        new_signal = "HOLD"
        log_details = self.get_log_details(ind)
        first_cycle = session.pop("first_cycle", False)

        if single_trade and (has_buy or has_sell):
            # Già dentro l'unico trade consentito: nessuna nuova entrata né
            # uscita da segnale, si attende solo la chiusura del Close at profit.
            new_signal = "BUY" if has_buy else "SELL"
        elif self.buy_condition(ind) and direction_filter in ("buy", "both"):
            new_signal = "BUY"
            if prev_signal != "BUY":
                log(trader_id, f"{self.get_log_header(ind)} | {trader.name} | {symbol}")
                log(trader_id, f"🔥 BUY signal per {symbol} {log_details}")

            if not has_buy:
                if self.reverse_on_buy(has_sell):
                    close_slave_position(trader_id)
                send_order(
                    trader_id, "buy",
                    volume=getattr(ind, "_order_volume_buy", getattr(ind, "_order_volume", None)),
                    volume_multiplier=getattr(ind, "_volume_multiplier_buy", getattr(ind, "_volume_multiplier", None)),
                )

        elif self.sell_condition(ind) and direction_filter in ("sell", "both"):
            new_signal = "SELL"
            if prev_signal != "SELL":
                log(trader_id, f"{self.get_log_header(ind)} | {trader.name} | {symbol}")
                log(trader_id, f"🔻 SELL signal per {symbol} {log_details}")

            if not has_sell:
                if self.reverse_on_sell(has_buy):
                    close_slave_position(trader_id)
                send_order(
                    trader_id, "sell",
                    volume=getattr(ind, "_order_volume_sell", getattr(ind, "_order_volume", None)),
                    volume_multiplier=getattr(ind, "_volume_multiplier_sell", getattr(ind, "_volume_multiplier", None)),
                )

        else:
            action = self.on_hold_action(ind, has_buy, has_sell, prev_signal)
            if action == "close_buy":
                close_slave_position(trader_id)
            elif action == "close_sell":
                close_slave_position(trader_id)
            # HOLD: 1 riga solo al cambio di stato (BUY/SELL → HOLD) o di regime
            if not getattr(self, "quiet_holds", False):
                regime = getattr(ind, "regime", None)
                regime_changed = (
                    regime is not None
                    and session.get("last_hold_reg") is not None
                    and regime != session.get("last_hold_reg")
                )
                if first_cycle or prev_signal != "HOLD" or regime_changed:
                    log(trader_id, f"⏸ HOLD per {symbol} [{self.name}] {self.get_hold_details(ind)} | {trader.name}")
                if regime is not None:
                    session["last_hold_reg"] = regime

        with sessions_lock:
            if trader_id in sessions:
                sessions[trader_id]["prev_signal"] = new_signal
                if new_signal != "HOLD" and getattr(ind, "adaptive_override_managed", False):
                    sessions[trader_id]["last_signal_score"] = getattr(ind, "_adaptive_score", None)
                    sessions[trader_id]["last_signal_config"] = getattr(ind, "_adaptive_config_version", None)
                    sessions[trader_id]["last_signal_direction"] = new_signal.lower()


# ─────────────────────── CONCRETE STRATEGIES ───────────────────────

class NoReverseStrategy(SignalStrategy):
    name = "BASE_NOHOLD"

    def __init__(self, close_on_hold=False):
        self.close_on_hold = close_on_hold

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        return Indicators(
            ema_short=compute_ema(df_m5, 5).iloc[-1],
            ema_long=compute_ema(df_m5, 15).iloc[-1],
            rsi=compute_rsi(df_m5, 14).iloc[-1],
        )

    def buy_condition(self, ind: Indicators) -> bool:
        return ind.ema_short > ind.ema_long and ind.rsi < 68

    def sell_condition(self, ind: Indicators) -> bool:
        return ind.ema_short < ind.ema_long and ind.rsi > 32

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        if not self.close_on_hold:
            return None
        if prev_signal == "BUY" and has_buy:
            return "close_buy"
        if prev_signal == "SELL" and has_sell:
            return "close_sell"
        return None


class EurUsdStrategy(SignalStrategy):
    name = "EURUSD_NOHOLD"

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        return Indicators(
            ema_short=compute_ema(df_m5, 5).iloc[-1],
            ema_long=compute_ema(df_m5, 20).iloc[-1],
            rsi=compute_rsi(df_m5, 14).iloc[-1],
        )

    def buy_condition(self, ind: Indicators) -> bool:
        return ind.ema_short > ind.ema_long and ind.rsi < 65

    def sell_condition(self, ind: Indicators) -> bool:
        return ind.ema_short < ind.ema_long and ind.rsi > 35


class SuperXauNoCloseStrategy(SignalStrategy):
    name = "SUPER"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    def __init__(self, regime_filter=True):
        self.regime_filter = regime_filter

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        ema_fast = compute_ema(df_m1, 9).iloc[-2]
        ema_slow = compute_ema(df_m1, 21).iloc[-2]
        rsi_m1 = compute_rsi(df_m1, 14).iloc[-2]
        macd, macd_sig = compute_macd(df_m1)

        hma_series = compute_hma(df_m5)
        hma_m5 = hma_series.iloc[-2]
        hma_m5_prev = hma_series.iloc[-3]

        ema_m15_series = compute_ema(df_m15, 50)
        ema_m15 = ema_m15_series.iloc[-2]
        price_m15 = df_m15["close"].iloc[-2]

        atr_series = compute_atr(df_m1)
        atr = atr_series.iloc[-2]
        atr_prev_mean = atr_series.rolling(10).mean().shift(1).iloc[-2]
        volatilty_expansion = atr > atr_prev_mean

        candle_body = abs(df_m1["close"].iloc[-2] - df_m1["open"].iloc[-2])
        is_spike = candle_body > (atr * 4)

        # ATR M5
        atr_m5_val = compute_atr_m5(df_m5)

        # ── Regime di volatilità (percentile ATR M15 + direzione EMA50) ──
        atr_m15_series = compute_atr(df_m15)
        atr_m15 = atr_m15_series.iloc[-2]
        atr_m15_pct = compute_rolling_percentile(atr_m15_series, REGIME_WINDOW).iloc[-2]
        ema_m15_prev = ema_m15_series.iloc[-10]
        if atr_m15 > 0 and pd.notna(atr_m15):
            trend_score = (ema_m15 - ema_m15_prev) / atr_m15
        else:
            trend_score = 0.0
        regime = compute_regime(atr_m15_pct, trend_score, is_spike)

        # ── Liquidity sweep (M1, candela chiusa) ──
        sweep_n = 10
        if len(df_m1) > sweep_n + 2:
            window = df_m1.iloc[-(sweep_n + 2):-2]
            recent_high = window["high"].max()
            recent_low = window["low"].min()
            c_high = df_m1["high"].iloc[-2]
            c_low = df_m1["low"].iloc[-2]
            c_close = df_m1["close"].iloc[-2]
            is_bearish_sweep = bool(c_high > recent_high and c_close < recent_high)
            is_bullish_sweep = bool(c_low < recent_low and c_close > recent_low)
        else:
            is_bearish_sweep = False
            is_bullish_sweep = False

        # ── Divergenza RSI (M1, confronto 6 candele fa) ──
        div_lookback = 6
        if len(df_m1) > div_lookback + 2:
            rsi_series = compute_rsi(df_m1, 14)
            price_now = df_m1["close"].iloc[-2]
            price_prev = df_m1["close"].iloc[-2 - div_lookback]
            rsi_now = rsi_series.iloc[-2]
            rsi_prev = rsi_series.iloc[-2 - div_lookback]
            is_bearish_divergence = bool(price_now > price_prev and rsi_now < rsi_prev)
            is_bullish_divergence = bool(price_now < price_prev and rsi_now > rsi_prev)
        else:
            is_bearish_divergence = False
            is_bullish_divergence = False

        # ── Volatility squeeze release (ATR M15 percentile) ──
        atr_m15_pct_series = compute_rolling_percentile(atr_m15_series, REGIME_WINDOW)
        atr_m15_pct_prev = atr_m15_pct_series.iloc[-3]
        is_squeeze_release = bool(
            pd.notna(atr_m15_pct_prev) and pd.notna(atr_m15_pct)
            and atr_m15_pct_prev < 0.10 and atr_m15_pct > 0.10
        )

        # ── FVG — Fair Value Gap (M1, ultime 8 candele) ──
        fvg_n = 8
        if len(df_m1) > fvg_n + 4:
            recent = df_m1.iloc[-(fvg_n + 2):-2]
            price_now = df_m1["close"].iloc[-2]
            c1_low = recent["low"].shift(2)
            c1_high = recent["high"].shift(2)
            c3_high = recent["high"]
            c3_low = recent["low"]
            # Bearish FVG sopra: gap tra c3.high e c1.low, prezzo sotto il gap
            has_bearish_fvg_above = bool(((c1_low > c3_high) & (c3_high > price_now)).any())
            # Bullish FVG sotto: gap tra c1.high e c3.low, prezzo sopra il gap
            has_bullish_fvg_below = bool(((c1_high < c3_low) & (c3_low < price_now)).any())
        else:
            has_bearish_fvg_above = False
            has_bullish_fvg_below = False

        return Indicators(
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            rsi_m1=rsi_m1,
            macd=macd.iloc[-2],
            macd_sig=macd_sig.iloc[-2],
            hma_m5=hma_m5,
            hma_m5_prev=hma_m5_prev,
            trend_macro_up=price_m15 > ema_m15,
            volatilty_expansion=volatilty_expansion,
            is_spike=is_spike,
            atr_m5_val=atr_m5_val,
            atr_m15_pct=atr_m15_pct,
            trend_score=trend_score,
            regime=regime,
            is_bearish_sweep=is_bearish_sweep,
            is_bullish_sweep=is_bullish_sweep,
            is_bearish_divergence=is_bearish_divergence,
            is_bullish_divergence=is_bullish_divergence,
            is_squeeze_release=is_squeeze_release,
            has_bearish_fvg_above=has_bearish_fvg_above,
            has_bullish_fvg_below=has_bullish_fvg_below,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if getattr(ind, "is_bearish_sweep", False):
            return False
        if getattr(ind, "is_bearish_divergence", False):
            return False
        if getattr(ind, "has_bearish_fvg_above", False):
            return False
        rsi_hi = 80 if ind.regime == "TREND" else 70
        return (
            ind.ema_fast > ind.ema_slow
            and ind.macd > ind.macd_sig
            and ind.hma_m5 > ind.hma_m5_prev
            and ind.trend_macro_up
            and 45 < ind.rsi_m1 < rsi_hi
            and ind.volatilty_expansion
            and not ind.is_spike
            and (not self.regime_filter or regime_ok(ind.regime))
        )

    def sell_condition(self, ind: Indicators) -> bool:
        if getattr(ind, "is_bullish_sweep", False):
            return False
        if getattr(ind, "is_bullish_divergence", False):
            return False
        if getattr(ind, "has_bullish_fvg_below", False):
            return False
        rsi_lo = 25 if ind.regime == "TREND" else 30
        return (
            ind.ema_fast < ind.ema_slow
            and ind.macd < ind.macd_sig
            and ind.hma_m5 < ind.hma_m5_prev
            and not ind.trend_macro_up
            and rsi_lo < ind.rsi_m1 < 55
            and ind.volatilty_expansion
            and not ind.is_spike
            and (not self.regime_filter or regime_ok(ind.regime))
        )

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        # ── SL/TP proporzionali al regime (2× SL, 3× TP in TREND) ──
        regime = getattr(ind, "regime", "NORMAL")
        if not regime_ok(regime):
            return None, None
        atr = ind.atr_m5_val
        if atr <= 0:
            return None, None
        if regime == "TREND":
            sl_f, tp_f = 2.0, 3.0
        else:
            sl_f, tp_f = 1.5, 2.2
        # Squeeze release: TP più ampio (movimento più grande atteso)
        if getattr(ind, "is_squeeze_release", False):
            tp_f += 0.5
        sl = int(atr * sl_f * 100)
        tp = int(atr * tp_f * 100)
        sl = max(500, min(sl, 2000))
        tp = max(sl + 100, min(tp, 3000))
        return sl, tp

    def get_log_details(self, ind: Indicators) -> str:
        atr = ind.atr_m5_val
        regime = getattr(ind, 'regime', 'NORMAL')
        sl_dyn = getattr(ind, '_final_sl', None)
        tp_dyn = getattr(ind, '_final_tp', None)
        if sl_dyn is None:
            if atr > 0:
                sl_f, tp_f = (2.0, 3.0) if regime == "TREND" else (1.5, 2.2)
                if getattr(ind, "is_squeeze_release", False):
                    tp_f += 0.5
                sl_dyn = max(500, min(int(atr * sl_f * 100), 2000))
                tp_dyn = max(sl_dyn + 100, min(int(atr * tp_f * 100), 3000))
            else:
                sl_dyn, tp_dyn = 0, 0
        flags = ""
        if getattr(ind, "is_bearish_sweep", False):
            flags += " SWEEP↓"
        elif getattr(ind, "is_bullish_sweep", False):
            flags += " SWEEP↑"
        if getattr(ind, "is_bearish_divergence", False):
            flags += " DIV↓"
        elif getattr(ind, "is_bullish_divergence", False):
            flags += " DIV↑"
        if getattr(ind, "is_squeeze_release", False):
            flags += " SQUEEZE"
        if getattr(ind, "has_bearish_fvg_above", False):
            flags += " FVG↓"
        elif getattr(ind, "has_bullish_fvg_below", False):
            flags += " FVG↑"
        return f"(ATR M5: {atr:.1f} SL:{sl_dyn} TP:{tp_dyn} REG:{regime}{flags})"

    def get_log_header(self, ind: Indicators) -> str:
        details = self.get_log_details(ind)
        return f"S-I-G-N-A-L [{self.name}] | {details}"


class SuperXauLiveStrategy(SignalStrategy):
    """
    SUPER LIVE: stessa logica di SUPER ma scatta sulla candela M1 IN
    FORMAZIONE (crossover EMA9 live) invece che su candela chiusa.
    Pensata per polling ad alta frequenza (es. 5-15s): la candela live
    viene rivalutata a ogni poll, quindi il segnale può scattare in tempo reale.
    """
    name = "SUPER_LIVE"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True
    live_candle = True
    quiet_holds = True

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        ema9 = compute_ema(df_m1, 9)
        ema21 = compute_ema(df_m1, 21)

        price_live = df_m1["close"].iloc[-1]
        price_prev = df_m1["close"].iloc[-2]
        ema_fast = ema9.iloc[-1]
        ema_fast_prev = ema9.iloc[-2]
        ema_slow = ema21.iloc[-1]

        rsi_m1 = compute_rsi(df_m1, 14).iloc[-1]
        macd, macd_sig = compute_macd(df_m1)

        hma_series = compute_hma(df_m5)
        hma_m5 = hma_series.iloc[-1]
        hma_m5_prev = hma_series.iloc[-2]

        ema_m15 = compute_ema(df_m15, 50).iloc[-1]
        price_m15 = df_m15["close"].iloc[-1]

        atr_series = compute_atr(df_m1)
        atr = atr_series.iloc[-1]
        volatilty_expansion = atr > atr_series.rolling(10).mean().iloc[-1]

        candle_body = abs(df_m1["close"].iloc[-1] - df_m1["open"].iloc[-1])
        is_spike = candle_body > (atr * 3)

        # ATR M5 (per SL/TP) — usa l'ultima candela M5 chiusa
        atr_m5_val = compute_atr_m5(df_m5)

        return Indicators(
            ema_fast=ema_fast,
            ema_fast_prev=ema_fast_prev,
            ema_slow=ema_slow,
            price_live=price_live,
            price_prev=price_prev,
            rsi_m1=rsi_m1,
            macd=macd.iloc[-1],
            macd_sig=macd_sig.iloc[-1],
            hma_m5=hma_m5,
            hma_m5_prev=hma_m5_prev,
            trend_macro_up=price_m15 > ema_m15,
            volatilty_expansion=volatilty_expansion,
            is_spike=is_spike,
            atr_m5_val=atr_m5_val,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        # cross fresco: prezzo sopra EMA9 sulla candela live, sotto alla chiusa
        return (
            ind.price_live > ind.ema_fast
            and ind.price_prev <= ind.ema_fast_prev
            and ind.ema_fast > ind.ema_slow
            and ind.macd > ind.macd_sig
            and ind.hma_m5 > ind.hma_m5_prev
            and ind.trend_macro_up
            and 45 < ind.rsi_m1 < 70
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def sell_condition(self, ind: Indicators) -> bool:
        return (
            ind.price_live < ind.ema_fast
            and ind.price_prev >= ind.ema_fast_prev
            and ind.ema_fast < ind.ema_slow
            and ind.macd < ind.macd_sig
            and ind.hma_m5 < ind.hma_m5_prev
            and not ind.trend_macro_up
            and 30 < ind.rsi_m1 < 55
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        # entri prima (candela live) → SL/TP più stretti: 1.5× / 2.5× ATR M5
        atr = ind.atr_m5_val
        if atr <= 0:
            return None, None
        sl = int(atr * 1.5 * 100)
        tp = int(atr * 2.5 * 100)
        sl = max(400, min(sl, 1500))
        tp = max(sl + 100, min(tp, 2500))
        return sl, tp

    def get_log_details(self, ind: Indicators) -> str:
        atr = ind.atr_m5_val
        sl_dyn = int(atr * 1.5 * 100) if atr > 0 else 0
        tp_dyn = int(atr * 2.5 * 100) if atr > 0 else 0
        return f"(ATR M5: {atr:.1f} SL:{sl_dyn} TP:{tp_dyn})"

    def get_log_header(self, ind: Indicators) -> str:
        details = self.get_log_details(ind)
        return f"S-I-G-N-A-L [{self.name}] | {details}"


class SuperXauProStrategy(SignalStrategy):
    name = "SUPER_PRO"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    def __init__(self, regime_filter=True):
        self.regime_filter = regime_filter

    def _get_session_params(self):
        now = datetime.now(ZoneInfo("Europe/Rome"))
        hour = now.hour
        minute = now.minute

        # Asia: 01:00-09:00 — bassa volatilità
        if 1 <= hour < 9:
            return {
                "label": "ASIA",
                "rsi_period": 21,
                "rsi_buy_min": 50, "rsi_buy_max": 78,
                "rsi_sell_min": 22, "rsi_sell_max": 50,
                "vol_expansion_mult": 1.3,
                "sl_atr_factor": 4.0,
                "tp_atr_factor": 2.0,
            }
        # London: 09:00-14:00 — media volatilità
        elif 9 <= hour < 14:
            return {
                "label": "LONDON",
                "rsi_period": 14,
                "rsi_buy_min": 45, "rsi_buy_max": 72,
                "rsi_sell_min": 28, "rsi_sell_max": 55,
                "vol_expansion_mult": 1.0,
                "sl_atr_factor": 3.0,
                "tp_atr_factor": 1.8,
            }
        # NY-London overlap: 14:00-17:30 — massima volatilità
        elif 14 <= hour < 17 or (hour == 17 and minute < 30):
            return {
                "label": "NY-LON",
                "rsi_period": 9,
                "rsi_buy_min": 42, "rsi_buy_max": 68,
                "rsi_sell_min": 32, "rsi_sell_max": 58,
                "vol_expansion_mult": 0.8,
                "sl_atr_factor": 2.5,
                "tp_atr_factor": 2.2,
            }
        # NY late: 17:30-22:00
        elif (hour == 17 and minute >= 30) or 18 <= hour < 22:
            return {
                "label": "NY",
                "rsi_period": 14,
                "rsi_buy_min": 45, "rsi_buy_max": 70,
                "rsi_sell_min": 30, "rsi_sell_max": 55,
                "vol_expansion_mult": 1.0,
                "sl_atr_factor": 3.0,
                "tp_atr_factor": 1.5,
            }
        # Chiuso / bassa liquidità: 22:00-01:00
        else:
            return {
                "label": "OFF",
                "rsi_period": 21,
                "rsi_buy_min": 55, "rsi_buy_max": 85,
                "rsi_sell_min": 15, "rsi_sell_max": 45,
                "vol_expansion_mult": 1.5,
                "sl_atr_factor": 5.0,
                "tp_atr_factor": 1.2,
            }

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        params = self._get_session_params()

        # ── M1 ──
        ema_fast = compute_ema(df_m1, 9).iloc[-2]
        ema_slow = compute_ema(df_m1, 21).iloc[-2]
        rsi_m1 = compute_rsi(df_m1, params["rsi_period"]).iloc[-2]
        macd, macd_sig = compute_macd(df_m1)

        # ── M5 ──
        hma_series = compute_hma(df_m5)
        hma_m5 = hma_series.iloc[-2]
        hma_m5_prev = hma_series.iloc[-3]

        # ── M15: EMA200 macro trend filter (vs SUPER che usa EMA50) ──
        ema_m15_200 = compute_ema(df_m15, 200).iloc[-2]
        price_m15 = df_m15["close"].iloc[-2]
        trend_macro_up = price_m15 > ema_m15_200

        # M15 EMA50 per conferma aggiuntiva
        ema_m15_50 = compute_ema(df_m15, 50).iloc[-2]
        trend_macro_50_up = price_m15 > ema_m15_50

        # ── Volatilità M1 ──
        atr_series = compute_atr(df_m1)
        atr = atr_series.iloc[-2]
        atr_mean = atr_series.rolling(10).mean().iloc[-2]
        volatility_expansion = atr > atr_mean * params["vol_expansion_mult"]

        candle_body = abs(df_m1["close"].iloc[-2] - df_m1["open"].iloc[-2])
        is_spike = candle_body > (atr * 3)

        # ── ATR M5 per SL/TP ──
        atr_m5_val = compute_atr_m5(df_m5)

        # ── Regime di volatilità (percentile ATR M15) ──
        atr_m15_series = compute_atr(df_m15)
        atr_m15_pct = compute_rolling_percentile(atr_m15_series, REGIME_WINDOW).iloc[-2]
        regime = compute_regime(atr_m15_pct, is_spike=is_spike)

        return Indicators(
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            rsi_m1=rsi_m1,
            macd=macd.iloc[-2],
            macd_sig=macd_sig.iloc[-2],
            hma_m5=hma_m5,
            hma_m5_prev=hma_m5_prev,
            trend_macro_up=trend_macro_up,
            trend_macro_50_up=trend_macro_50_up,
            volatility_expansion=volatility_expansion,
            is_spike=is_spike,
            atr_m5_val=atr_m5_val,
            atr_m1=atr,
            atr_m15_pct=atr_m15_pct,
            regime=regime,
            session_label=params["label"],
        )

    def buy_condition(self, ind: Indicators) -> bool:
        params = self._get_session_params()
        # 1) Trend filter: solo long se sopra EMA200
        if not ind.trend_macro_up:
            return False
        # 2) Multi-timeframe: EMA50 M15 deve confermare
        if not ind.trend_macro_50_up:
            return False
        if self.regime_filter and not regime_ok(ind.regime):
            return False
        return (
            ind.ema_fast > ind.ema_slow
            and ind.macd > ind.macd_sig
            and ind.hma_m5 > ind.hma_m5_prev
            and params["rsi_buy_min"] < ind.rsi_m1 < params["rsi_buy_max"]
            and ind.volatility_expansion
            and not ind.is_spike
        )

    def sell_condition(self, ind: Indicators) -> bool:
        params = self._get_session_params()
        # 1) Trend filter: solo short se sotto EMA200
        if ind.trend_macro_up:
            return False
        # 2) Multi-timeframe: EMA50 M15 deve confermare
        if ind.trend_macro_50_up:
            return False
        if self.regime_filter and not regime_ok(ind.regime):
            return False
        return (
            ind.ema_fast < ind.ema_slow
            and ind.macd < ind.macd_sig
            and ind.hma_m5 < ind.hma_m5_prev
            and params["rsi_sell_min"] < ind.rsi_m1 < params["rsi_sell_max"]
            and ind.volatility_expansion
            and not ind.is_spike
        )

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        params = self._get_session_params()
        regime = getattr(ind, "regime", "NORMAL")
        if not regime_ok(regime):
            return None, None
        atr = ind.atr_m5_val
        if atr <= 0:
            return None, None
        scale = 1.0 if regime == "TREND" else 0.8
        sl = int(atr * params["sl_atr_factor"] * 10 * scale)
        tp = int(atr * params["tp_atr_factor"] * 10 * scale)
        sl = max(300, min(sl, 2000))
        tp = max(sl + 100, min(tp, 3000))
        return sl, tp

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        # 4) Exit rule: chiudi se trend macro inverte
        if has_buy and not ind.trend_macro_up and ind.hma_m5 < ind.hma_m5_prev:
            return "close_buy"
        if has_sell and ind.trend_macro_up and ind.hma_m5 > ind.hma_m5_prev:
            return "close_sell"
        return None

    def get_log_details(self, ind: Indicators) -> str:
        return f"(ATR:{ind.atr_m5_val:.1f} S:{ind.session_label} RSI:{ind.rsi_m1:.0f} Trend:{'UP' if ind.trend_macro_up else 'DOWN'} REG:{getattr(ind, 'regime', 'NORMAL')})"

    def get_log_header(self, ind: Indicators) -> str:
        details = self.get_log_details(ind)
        return f"S-I-G-N-A-L [{self.name}] | {details}"


class MsftStrategy(SignalStrategy):
    name = "MSFT"
    requires_m1 = False
    requires_m5 = True
    requires_m15 = True

    def _is_us_market_open(self) -> bool:
        """Verifica se il mercato azionario USA è aperto (9:30-16:00 ET, lun-ven)."""
        now = datetime.now(ZoneInfo("America/New_York"))
        if now.isoweekday() > 5:
            return False
        return 9.5 <= now.hour + now.minute / 60 < 16.0

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        df = df_m5

        # ATR M5 (candela chiusa)
        atr_m5 = compute_atr(df, 14).iloc[-2]

        # Volume
        volume_avg = df["tick_volume"].rolling(20).mean().iloc[-2]
        volume_now = df["tick_volume"].iloc[-2]

        # HMA slope su 3 candele (15 min)
        hma_series = compute_hma(df)
        hma_slope = hma_series.iloc[-2] - hma_series.iloc[-5]

        # Spike detection
        candle_body = abs(df["close"].iloc[-2] - df["open"].iloc[-2])
        is_spike = candle_body > atr_m5 * 3 if atr_m5 > 0 else False

        # Trend macro M15
        ema20_m15 = compute_ema(df_m15, 20).iloc[-2]
        price_m15 = df_m15["close"].iloc[-2]
        trend_macro_up = price_m15 > ema20_m15

        # US market session
        us_open = self._is_us_market_open()

        # Divergenza RSI (M5, confronto 3 candele fa)
        div_n = 3
        if len(df) > div_n + 2:
            rsi_series = compute_rsi(df, 14)
            p_now = df["close"].iloc[-2]
            p_prev = df["close"].iloc[-2 - div_n]
            r_now = rsi_series.iloc[-2]
            r_prev = rsi_series.iloc[-2 - div_n]
            is_bearish_div = bool(p_now > p_prev and r_now < r_prev)
            is_bullish_div = bool(p_now < p_prev and r_now > r_prev)
        else:
            is_bearish_div = False
            is_bullish_div = False

        return Indicators(
            ema_short=compute_ema(df, 5).iloc[-2],
            ema_long=compute_ema(df, 15).iloc[-2],
            rsi=compute_rsi(df, 14).iloc[-2],
            hma_slope=hma_slope,
            volume_ok=volume_now > volume_avg * 1.2 if volume_avg > 0 else True,
            atr_m5=atr_m5,
            is_spike=is_spike,
            trend_macro_up=trend_macro_up,
            us_market_open=us_open,
            is_bearish_divergence=is_bearish_div,
            is_bullish_divergence=is_bullish_div,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if getattr(ind, "is_bearish_divergence", False):
            return False
        return (
            ind.us_market_open
            and not ind.is_spike
            and ind.ema_short > ind.ema_long
            and ind.hma_slope > 0
            and ind.trend_macro_up
            and 40 < ind.rsi < 72
            and ind.volume_ok
        )

    def sell_condition(self, ind: Indicators) -> bool:
        if getattr(ind, "is_bullish_divergence", False):
            return False
        return (
            ind.us_market_open
            and not ind.is_spike
            and ind.ema_short < ind.ema_long
            and ind.hma_slope < 0
            and not ind.trend_macro_up
            and 28 < ind.rsi < 60
            and ind.volume_ok
        )

    def get_dynamic_sl_tp(self, ind: Indicators):
        atr = getattr(ind, "atr_m5", 0)
        if atr <= 0:
            return 120, 250
        sl = max(150, int(atr * 1.5 * 100))
        tp = max(sl + 100, int(atr * 2.5 * 100))
        return sl, tp

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        # Time exit: chiudi se posizione aperta da > 30 min
        if (has_buy or has_sell) and getattr(ind, "position_age_seconds", 0) > 1800:
            return "close_buy" if has_buy else "close_sell"
        return None

    def get_log_details(self, ind: Indicators) -> str:
        atr = getattr(ind, "atr_m5", 0)
        div = ""
        if getattr(ind, "is_bearish_divergence", False):
            div = " DIV↓"
        elif getattr(ind, "is_bullish_divergence", False):
            div = " DIV↑"
        return f"(EMA5:{ind.ema_short:.2f} EMA15:{ind.ema_long:.2f} RSI:{ind.rsi:.1f} ATR:{atr:.2f} US:{'✓' if ind.us_market_open else '✗'}{div})"

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False


class MsftProStrategy(SignalStrategy):
    """MSFT_PRO: migliorata rispetto a MSFT base.
    - RSI stretto (45-65 buy / 35-55 sell)
    - Skip primi 15 min post-open (9:30-9:45 ET)
    - Filtro VWAP (price > VWAP per buy, < per sell)
    - EMA gap distance (gap > 0.3×ATR, non solo segno)
    - Volume in aumento (vol_now > vol_prev E vol_now > avg×1.3)
    - Trailing stop ATR (chiude se prezzo torna sotto/sopra entry -/+ 1×ATR)
    """
    name = "MSFT_PRO"
    requires_m1 = False
    requires_m5 = True
    requires_m15 = True

    def _is_us_market_open(self) -> bool:
        now = datetime.now(ZoneInfo("America/New_York"))
        if now.isoweekday() > 5:
            return False
        return 9.5 <= now.hour + now.minute / 60 < 16.0

    def _is_post_open_noise(self) -> bool:
        """True nei primi 15 min dopo open (9:30-9:45 ET)."""
        now = datetime.now(ZoneInfo("America/New_York"))
        if now.isoweekday() > 5:
            return False
        t = now.hour + now.minute / 60
        return 9.5 <= t < 9.75

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        df = df_m5

        # ATR M5
        prev_close = df["close"].shift(1)
        tr = df.apply(lambda r: max(
            r["high"] - r["low"],
            abs(r["high"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
            abs(r["low"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
        ), axis=1)
        atr_m5 = tr.rolling(14).mean().iloc[-1]

        # EMA + gap distance
        ema_short = compute_ema(df, 5).iloc[-1]
        ema_long = compute_ema(df, 15).iloc[-1]
        ema_gap = abs(ema_short - ema_long)
        ema_gap_ok = ema_gap > atr_m5 * 0.3 if atr_m5 > 0 else False

        # RSI
        rsi = compute_rsi(df, 14).iloc[-1]

        # HMA slope
        hma_series = compute_hma(df)
        hma_slope = hma_series.iloc[-1] - hma_series.iloc[-4]

        # VWAP (session-based: usa le candele M5 dall'open)
        # Approssimazione: VWAP = sum(typical_price × vol) / sum(vol) sulle ultime 78 candele M5 (6.5h)
        lookback = min(78, len(df))
        df_vwap = df.iloc[-lookback:]
        tp = (df_vwap["high"] + df_vwap["low"] + df_vwap["close"]) / 3
        vol = df_vwap["tick_volume"]
        vwap = (tp * vol).sum() / vol.sum() if vol.sum() > 0 else df_vwap["close"].iloc[-1]

        # Volume momentum: vol_now > vol_prev E vol_now > avg×1.3
        volume_avg = df["tick_volume"].rolling(20).mean().iloc[-1]
        volume_now = df["tick_volume"].iloc[-1]
        volume_prev = df["tick_volume"].iloc[-2]
        volume_ok = (volume_now > volume_prev and volume_now > volume_avg * 1.3) if volume_avg > 0 else False

        # Spike
        candle_body = abs(df["close"].iloc[-1] - df["open"].iloc[-1])
        is_spike = candle_body > atr_m5 * 3 if atr_m5 > 0 else False

        # Trend macro M15
        ema20_m15 = compute_ema(df_m15, 20).iloc[-1]
        price_m15 = df_m15["close"].iloc[-1]
        trend_macro_up = price_m15 > ema20_m15

        # Session
        us_open = self._is_us_market_open()
        post_open_noise = self._is_post_open_noise()

        price = df["close"].iloc[-1]

        return Indicators(
            ema_short=ema_short,
            ema_long=ema_long,
            ema_gap_ok=ema_gap_ok,
            rsi=rsi,
            hma_slope=hma_slope,
            vwap=vwap,
            price=price,
            volume_ok=volume_ok,
            atr_m5=atr_m5,
            is_spike=is_spike,
            trend_macro_up=trend_macro_up,
            us_market_open=us_open,
            post_open_noise=post_open_noise,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        return (
            ind.us_market_open
            and not ind.post_open_noise
            and not ind.is_spike
            and ind.ema_short > ind.ema_long
            and ind.ema_gap_ok
            and ind.hma_slope > 0
            and ind.trend_macro_up
            and ind.price > ind.vwap
            and 45 < ind.rsi < 65
            and ind.volume_ok
        )

    def sell_condition(self, ind: Indicators) -> bool:
        return (
            ind.us_market_open
            and not ind.post_open_noise
            and not ind.is_spike
            and ind.ema_short < ind.ema_long
            and ind.ema_gap_ok
            and ind.hma_slope < 0
            and not ind.trend_macro_up
            and ind.price < ind.vwap
            and 35 < ind.rsi < 55
            and ind.volume_ok
        )

    def get_dynamic_sl_tp(self, ind: Indicators):
        atr = getattr(ind, "atr_m5", 0)
        if atr <= 0:
            return 150, 300
        sl = max(150, int(atr * 1.5 * 100))
        tp = max(sl + 100, int(atr * 2.5 * 100))
        return sl, tp

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        # Trailing stop ATR: chiudi se prezzo torna oltre 1×ATR dall'entry
        entry = getattr(ind, "entry_price", None)
        atr = getattr(ind, "atr_m5", 0)
        if entry and atr > 0:
            if has_buy and ind.price < entry - atr:
                return "close_buy"
            if has_sell and ind.price > entry + atr:
                return "close_sell"
        # Fallback time exit: 45 min max
        if (has_buy or has_sell) and getattr(ind, "position_age_seconds", 0) > 2700:
            return "close_buy" if has_buy else "close_sell"
        return None

    def get_log_details(self, ind: Indicators) -> str:
        atr = getattr(ind, "atr_m5", 0)
        vwap = getattr(ind, "vwap", 0)
        return (f"(EMA5:{ind.ema_short:.2f} EMA15:{ind.ema_long:.2f} RSI:{ind.rsi:.1f} "
                f"VWAP:{vwap:.2f} ATR:{atr:.2f} US:{'✓' if ind.us_market_open else '✗'})")

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False


class MsftScalpStrategy(SignalStrategy):
    """MSFT_SCALP — Scalper M1 su MSFT con 3 trigger discreti.

    1. ORB: Opening Range Breakout (9:45-11:00 ET)
    2. VWAP Stretch Reversion: fade dello stretch senza volume
    3. Momentum Burst: follow-through su burst di volume 3×

    Hold max 15 min. SL stretto (0.75×ATR M1). Volume = conferma primaria.
    """
    name = "MSFT_SCALP"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    def _is_us_market_open(self) -> bool:
        now = datetime.now(ZoneInfo("America/New_York"))
        if now.isoweekday() > 5:
            return False
        return 9.5 <= now.hour + now.minute / 60 < 16.0

    def _is_lunch_lull(self) -> bool:
        """11:30-13:30 ET: spread largo, volume basso, niente trade."""
        now = datetime.now(ZoneInfo("America/New_York"))
        if now.isoweekday() > 5:
            return False
        t = now.hour + now.minute / 60
        return 11.5 <= t < 13.5

    def _is_orb_window(self) -> bool:
        """9:45-11:00 ET: finestra per il trigger ORB."""
        now = datetime.now(ZoneInfo("America/New_York"))
        if now.isoweekday() > 5:
            return False
        t = now.hour + now.minute / 60
        return 9.75 <= t < 11.0

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        df = df_m1

        # ATR M1
        atr_m1 = compute_atr(df).iloc[-2]

        # ATR M5 (contesto)
        atr_m5 = compute_atr(df_m5).iloc[-2]

        # RSI M1
        rsi_m1 = compute_rsi(df, 14).iloc[-2]

        # Volume M1
        vol_avg_m1 = df["tick_volume"].rolling(20).mean().iloc[-2]
        vol_now_m1 = df["tick_volume"].iloc[-2]
        vol_prev_m1 = df["tick_volume"].iloc[-3]

        # VWAP M5 (session approximation: last 78 candles = 6.5h)
        lookback = min(78, len(df_m5))
        df_vwap = df_m5.iloc[-lookback:]
        tp_vwap = (df_vwap["high"] + df_vwap["low"] + df_vwap["close"]) / 3
        vol_vwap = df_vwap["tick_volume"]
        vwap = (tp_vwap * vol_vwap).sum() / vol_vwap.sum() if vol_vwap.sum() > 0 else df_m5["close"].iloc[-1]

        # Price
        price = df["close"].iloc[-2]

        # ── ORB: Opening Range (prime 15 candele M1 dopo 9:30 ET) ──
        orb_high = None
        orb_low = None
        orb_range = 0
        if "time" in df.columns:
            df_orb = df.copy()
            df_orb["time_et"] = df_orb["time"].dt.tz_localize("UTC").dt.tz_convert("America/New_York")
            mask = (df_orb["time_et"].dt.hour == 9) & (df_orb["time_et"].dt.minute >= 30)
            orb_df = df_orb[mask].head(15)
            if len(orb_df) >= 5:
                orb_high = orb_df["high"].max()
                orb_low = orb_df["low"].min()
                orb_range = orb_high - orb_low

        # ── Momentum Burst detection ──
        candle_body = abs(df["close"].iloc[-2] - df["open"].iloc[-2])
        is_burst = (
            atr_m1 > 0
            and vol_avg_m1 > 0
            and candle_body > atr_m1 * 2
            and vol_now_m1 > vol_avg_m1 * 3
        )
        burst_direction = 1 if df["close"].iloc[-2] > df["open"].iloc[-2] else -1
        burst_body = candle_body if is_burst else 0

        # ── VWAP Stretch detection ──
        vwap_dist = (price - vwap) / atr_m1 if atr_m1 > 0 else 0
        vol_declining = vol_now_m1 < vol_prev_m1

        # ── Session flags ──
        us_open = self._is_us_market_open()
        lunch = self._is_lunch_lull()
        orb_window = self._is_orb_window()

        # ── Regime detection ──
        adx_df = compute_adx(df_m5)
        adx_m5 = adx_df["ADX"].iloc[-2] if len(adx_df) > 14 else 0
        atr_series_m5 = compute_atr(df_m5)
        atr_pct_m5 = (atr_series_m5.rolling(100).rank(pct=True).iloc[-2] * 100) if len(atr_series_m5) >= 20 else 50
        ema50_m15 = compute_ema(df_m15, 50).iloc[-2] if df_m15 is not None and len(df_m15) >= 50 else None
        price_m15 = df_m15["close"].iloc[-2] if df_m15 is not None else None
        trend_bias = 0  # 0=NEUTRAL, 1=BULL, -1=BEAR
        if ema50_m15 is not None and price_m15 is not None:
            trend_bias = 1 if price_m15 > ema50_m15 else -1
        regime = "TREND" if adx_m5 > 20 else "RANGE"

        return Indicators(
            price=price,
            atr_m1=atr_m1,
            atr_m5=atr_m5,
            rsi_m1=rsi_m1,
            vwap=vwap,
            vwap_dist=vwap_dist,
            vol_now=vol_now_m1,
            vol_avg=vol_avg_m1,
            vol_declining=vol_declining,
            orb_high=orb_high,
            orb_low=orb_low,
            orb_range=orb_range,
            is_burst=is_burst,
            burst_direction=burst_direction,
            burst_body=burst_body,
            us_market_open=us_open,
            lunch=lunch,
            orb_window=orb_window,
            adx_m5=adx_m5,
            atr_pct_m5=atr_pct_m5,
            trend_bias=trend_bias,
            regime=regime,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if not ind.us_market_open or ind.lunch:
            return False

        regime = getattr(ind, "regime", "RANGE")
        bias = getattr(ind, "trend_bias", 0)

        # TREND: solo breakout/burst con trend; RANGE: solo mean reversion
        if regime == "TREND":
            if bias == -1:
                return False  # contro-trend: niente buy
            # Trigger 1: ORB breakout up
            if ind.orb_window and ind.orb_high and ind.orb_range > 0:
                if ind.price > ind.orb_high and ind.vol_now > ind.vol_avg * 2:
                    return True
            # Trigger 3: Momentum burst up
            if ind.is_burst and ind.burst_direction > 0:
                return True
        else:  # RANGE
            # Trigger 2: VWAP stretch reversion
            if ind.vwap_dist < -1.5 and ind.rsi_m1 < 30 and ind.vol_declining:
                return True

        return False

    def sell_condition(self, ind: Indicators) -> bool:
        if not ind.us_market_open or ind.lunch:
            return False

        regime = getattr(ind, "regime", "RANGE")
        bias = getattr(ind, "trend_bias", 0)

        if regime == "TREND":
            if bias == 1:
                return False  # contro-trend: niente sell
            # Trigger 1: ORB breakout down
            if ind.orb_window and ind.orb_low and ind.orb_range > 0:
                if ind.price < ind.orb_low and ind.vol_now > ind.vol_avg * 2:
                    return True
            # Trigger 3: Momentum burst down
            if ind.is_burst and ind.burst_direction < 0:
                return True
        else:  # RANGE
            # Trigger 2: VWAP stretch reversion
            if ind.vwap_dist > 1.5 and ind.rsi_m1 > 70 and ind.vol_declining:
                return True

        return False

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        atr = ind.atr_m1
        if atr <= 0:
            return 50, 100

        regime = getattr(ind, "regime", "RANGE")

        # SL: RANGE stretto (0.75×ATR), TREND più largo (1.5×ATR)
        sl_mult = 1.5 if regime == "TREND" else 0.75
        sl = max(30, int(atr * sl_mult * 100))

        # TP: dipende dal trigger
        if ind.orb_window and ind.orb_range > 0:
            tp = int(ind.orb_range * 100)
        elif abs(ind.vwap_dist) > 1.5:
            tp = int(abs(ind.vwap_dist) * atr * 100)
        elif ind.is_burst and ind.burst_body > 0:
            tp = int(ind.burst_body * 1.5 * 100)
        else:
            tp = int(atr * 1.5 * 100)

        sl = min(sl, 400 if regime == "TREND" else 300)
        tp = max(sl + 20, min(tp, 600 if regime == "TREND" else 500))
        return sl, tp

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        # Time exit: 15 min max (scalping)
        if (has_buy or has_sell) and getattr(ind, "position_age_seconds", 0) > 900:
            return "close_buy" if has_buy else "close_sell"
        return None

    def get_log_details(self, ind: Indicators) -> str:
        trigger = "?"
        if ind.orb_window and ind.orb_high and ind.price > ind.orb_high:
            trigger = "ORB↑"
        elif ind.orb_window and ind.orb_low and ind.price < ind.orb_low:
            trigger = "ORB↓"
        elif ind.vwap_dist > 1.5:
            trigger = "VWAP↑"
        elif ind.vwap_dist < -1.5:
            trigger = "VWAP↓"
        elif ind.is_burst:
            trigger = f"BURST{'↑' if ind.burst_direction > 0 else '↓'}"

        regime = getattr(ind, "regime", "?")
        bias = getattr(ind, "trend_bias", 0)
        bias_str = "BULL" if bias == 1 else ("BEAR" if bias == -1 else "NEUT")

        return (f"(TRIG:{trigger} REG:{regime}/{bias_str} P:{ind.price:.2f} "
                f"VWAP:{ind.vwap:.2f} RSI:{ind.rsi_m1:.0f} "
                f"ADX:{getattr(ind, 'adx_m5', 0):.0f} "
                f"VOL:{ind.vol_now:.0f}/{ind.vol_avg:.0f} "
                f"{'LUNCH' if ind.lunch else 'OK'})")


class NvdaStrategy(SignalStrategy):
    name = "NVDA"
    requires_m1 = False
    requires_m5 = False
    requires_m15 = True

    def _is_us_market_open(self) -> bool:
        """Verifica se il mercato azionario USA è aperto (9:30-16:00 ET, lun-ven)."""
        now = datetime.now(ZoneInfo("America/New_York"))
        if now.isoweekday() > 5:
            return False
        return 9.5 <= now.hour + now.minute / 60 < 16.0

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        df = df_m15
        volume_avg = df["tick_volume"].rolling(20).mean().iloc[-1]
        volume_now = df["tick_volume"].iloc[-1]

        prev_close = df["close"].shift(1)
        tr = df.apply(lambda r: max(
            r["high"] - r["low"],
            abs(r["high"] - prev_close.iloc[r.name]) if pd.notna(prev_close.iloc[r.name]) else r["high"] - r["low"],
            abs(r["low"] - prev_close.iloc[r.name]) if pd.notna(prev_close.iloc[r.name]) else r["high"] - r["low"]
        ), axis=1)
        atr_m15 = tr.rolling(14).mean().iloc[-1]

        # Spike detection
        candle_body = abs(df["close"].iloc[-1] - df["open"].iloc[-1])
        is_spike = candle_body > atr_m15 * 3 if atr_m15 > 0 else False

        # US market session
        us_open = self._is_us_market_open()

        ema5 = compute_ema(df, 5)
        ema13 = compute_ema(df, 13)
        ema20 = compute_ema(df, 20)
        ema50 = compute_ema(df, 50)

        return Indicators(
            ema_short=ema5.iloc[-1],
            ema_long=ema20.iloc[-1],
            ema13=ema13.iloc[-1],
            ema_long200=compute_ema(df, 200).iloc[-1],
            ema_short_prev=ema5.iloc[-2],
            ema_long_prev=ema20.iloc[-2],
            rsi=compute_rsi(df, 14).iloc[-1],
            rsi_prev=compute_rsi(df, 14).iloc[-2],
            hma=compute_hma(df).iloc[-1],
            hma_prev=compute_hma(df).iloc[-2],
            trend_macro_up=df["close"].iloc[-1] > ema50.iloc[-1],
            price_prev=df["close"].iloc[-2],
            volume_ok=volume_now > volume_avg * 1.0 if volume_avg > 0 else True,
            atr_m15=atr_m15,
            is_spike=is_spike,
            us_market_open=us_open,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if not ind.us_market_open or ind.is_spike:
            return False
        rsi_bounce = (
            ind.rsi_prev is not None
            and ind.rsi_prev < 35
            and ind.rsi > 35
            and ind.ema_short > ind.ema_long
        )
        ema_rsi_mid = (
            40 < ind.rsi < 65
            and ind.ema_short > getattr(ind, 'ema13', ind.ema_long)
        )
        pullback = (
            ind.price_prev is not None
            and ind.ema_long_prev is not None
            and ind.price_prev <= ind.ema_long_prev
            and ind.ema_short > ind.ema_long
            and ind.rsi < 55
        )
        return rsi_bounce or ema_rsi_mid or pullback

    def sell_condition(self, ind: Indicators) -> bool:
        return False

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        if has_buy and ind.ema_short < ind.ema_long:
            return "close_buy"
        return None

    def get_dynamic_sl_tp(self, ind: Indicators):
        atr = getattr(ind, "atr_m15", 0)
        if atr <= 0:
            return 150, 500
        sl = max(200, int(atr * 2.0 * 100))
        tp = max(sl + 200, int(atr * 4.0 * 100))
        return sl, tp

    def get_log_details(self, ind: Indicators) -> str:
        atr = getattr(ind, 'atr_m15', 0) or 0
        return f"(EMA5>{ind.ema_short:.1f} EMA20>{ind.ema_long:.1f} RSI:{ind.rsi:.0f} ATR:{atr:.2f} US:{'✓' if ind.us_market_open else '✗'})"

    def get_log_header(self, ind: Indicators) -> str:
        return f"S-I-G-N-A-L [{self.name}] | {self.get_log_details(ind)}"


class SuperUsdJpyStrategy(SignalStrategy):
    name = "SUPER_USDJPY"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    def _in_session(self) -> bool:
        """Trade solo 07:00-20:00 UTC (London+NY)."""
        h = datetime.now(ZoneInfo("UTC")).hour
        return 7 <= h < 20

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        ema_fast = compute_ema(df_m1, 9).iloc[-2]
        ema_slow = compute_ema(df_m1, 21).iloc[-2]
        rsi_m1 = compute_rsi(df_m1, 14).iloc[-2]
        macd, macd_sig = compute_macd(df_m1)

        hma_series = compute_hma(df_m5)
        hma_m5 = hma_series.iloc[-2]
        hma_m5_prev = hma_series.iloc[-3]

        ema_m15 = compute_ema(df_m15, 50).iloc[-2]
        price_m15 = df_m15["close"].iloc[-2]

        atr_series = compute_atr(df_m1)
        atr = atr_series.iloc[-2]
        volatilty_expansion = atr > atr_series.rolling(10).mean().iloc[-2]

        candle_body = abs(df_m1["close"].iloc[-2] - df_m1["open"].iloc[-2])
        is_spike = candle_body > (atr * 3)

        atr_m5_val = compute_atr_m5(df_m5)

        return Indicators(
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            rsi_m1=rsi_m1,
            macd=macd.iloc[-2],
            macd_sig=macd_sig.iloc[-2],
            hma_m5=hma_m5,
            hma_m5_prev=hma_m5_prev,
            trend_macro_up=price_m15 > ema_m15,
            volatilty_expansion=volatilty_expansion,
            is_spike=is_spike,
            atr_m5_val=atr_m5_val,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if not self._in_session():
            return False
        return (
            ind.ema_fast > ind.ema_slow
            and ind.macd > ind.macd_sig
            and ind.hma_m5 > ind.hma_m5_prev
            and ind.trend_macro_up
            and 40 < ind.rsi_m1 < 68
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def sell_condition(self, ind: Indicators) -> bool:
        if not self._in_session():
            return False
        return (
            ind.ema_fast < ind.ema_slow
            and ind.macd < ind.macd_sig
            and ind.hma_m5 < ind.hma_m5_prev
            and not ind.trend_macro_up
            and 32 < ind.rsi_m1 < 60
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        if ind.atr_m5_val <= 0.050:
            return 500, 600
        return None, None

    def get_log_details(self, ind: Indicators) -> str:
        return f"(ATR M5: {ind.atr_m5_val:.4f})"

    def get_log_header(self, ind: Indicators) -> str:
        details = self.get_log_details(ind)
        return f"S-I-G-N-A-L [{self.name}] | {details}"


class GbpUsdStrategy(SignalStrategy):
    name = "GBPUSD"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    def _in_session(self) -> bool:
        h = datetime.now(ZoneInfo("UTC")).hour
        return 7 <= h < 20

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        ema_fast = compute_ema(df_m1, 9).iloc[-2]
        ema_slow = compute_ema(df_m1, 21).iloc[-2]
        rsi_m1 = compute_rsi(df_m1, 14).iloc[-2]
        macd, macd_sig = compute_macd(df_m1)

        hma_series = compute_hma(df_m5)
        hma_m5 = hma_series.iloc[-2]
        hma_m5_prev = hma_series.iloc[-3]

        ema_m15 = compute_ema(df_m15, 50).iloc[-2]
        price_m15 = df_m15["close"].iloc[-2]

        atr_series = compute_atr(df_m1)
        atr = atr_series.iloc[-2]
        volatilty_expansion = atr > atr_series.rolling(10).mean().iloc[-2]

        candle_body = abs(df_m1["close"].iloc[-2] - df_m1["open"].iloc[-2])
        is_spike = candle_body > (atr * 3)

        atr_m5_val = compute_atr_m5(df_m5)

        return Indicators(
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            rsi_m1=rsi_m1,
            macd=macd.iloc[-2],
            macd_sig=macd_sig.iloc[-2],
            hma_m5=hma_m5,
            hma_m5_prev=hma_m5_prev,
            trend_macro_up=price_m15 > ema_m15,
            volatilty_expansion=volatilty_expansion,
            is_spike=is_spike,
            atr_m5_val=atr_m5_val,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if not self._in_session():
            return False
        return (
            ind.ema_fast > ind.ema_slow
            and ind.macd > ind.macd_sig
            and ind.hma_m5 > ind.hma_m5_prev
            and ind.trend_macro_up
            and 40 < ind.rsi_m1 < 70
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def sell_condition(self, ind: Indicators) -> bool:
        if not self._in_session():
            return False
        return (
            ind.ema_fast < ind.ema_slow
            and ind.macd < ind.macd_sig
            and ind.hma_m5 < ind.hma_m5_prev
            and not ind.trend_macro_up
            and 30 < ind.rsi_m1 < 60
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        if ind.atr_m5_val <= 0.0012:
            return 500, 600
        return None, None

    def get_log_details(self, ind: Indicators) -> str:
        return f"(ATR M5: {ind.atr_m5_val:.5f})"

    def get_log_header(self, ind: Indicators) -> str:
        details = self.get_log_details(ind)
        return f"S-I-G-N-A-L [{self.name}] | {details}"


class GbpJpyStrategy(SignalStrategy):
    name = "GBPJPY"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    def _in_session(self) -> bool:
        h = datetime.now(ZoneInfo("UTC")).hour
        return 7 <= h < 20

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        ema_fast = compute_ema(df_m1, 9).iloc[-2]
        ema_slow = compute_ema(df_m1, 21).iloc[-2]
        rsi_m1 = compute_rsi(df_m1, 14).iloc[-2]
        macd, macd_sig = compute_macd(df_m1)

        hma_series = compute_hma(df_m5)
        hma_m5 = hma_series.iloc[-2]
        hma_m5_prev = hma_series.iloc[-3]

        ema_m15 = compute_ema(df_m15, 50).iloc[-2]
        price_m15 = df_m15["close"].iloc[-2]

        atr_series = compute_atr(df_m1)
        atr = atr_series.iloc[-2]
        volatilty_expansion = atr > atr_series.rolling(10).mean().iloc[-2]

        candle_body = abs(df_m1["close"].iloc[-2] - df_m1["open"].iloc[-2])
        is_spike = candle_body > (atr * 3)

        atr_m5_val = compute_atr_m5(df_m5)

        return Indicators(
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            rsi_m1=rsi_m1,
            macd=macd.iloc[-2],
            macd_sig=macd_sig.iloc[-2],
            hma_m5=hma_m5,
            hma_m5_prev=hma_m5_prev,
            trend_macro_up=price_m15 > ema_m15,
            volatilty_expansion=volatilty_expansion,
            is_spike=is_spike,
            atr_m5_val=atr_m5_val,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if not self._in_session():
            return False
        return (
            ind.ema_fast > ind.ema_slow
            and ind.macd > ind.macd_sig
            and ind.hma_m5 > ind.hma_m5_prev
            and ind.trend_macro_up
            and 35 < ind.rsi_m1 < 75
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def sell_condition(self, ind: Indicators) -> bool:
        if not self._in_session():
            return False
        return (
            ind.ema_fast < ind.ema_slow
            and ind.macd < ind.macd_sig
            and ind.hma_m5 < ind.hma_m5_prev
            and not ind.trend_macro_up
            and 25 < ind.rsi_m1 < 65
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        if ind.atr_m5_val <= 0.080:
            return 800, 1000
        return None, None

    def get_log_details(self, ind: Indicators) -> str:
        return f"(ATR M5: {ind.atr_m5_val:.4f})"

    def get_log_header(self, ind: Indicators) -> str:
        details = self.get_log_details(ind)
        return f"S-I-G-N-A-L [{self.name}] | {details}"


class AudJpyStrategy(SignalStrategy):
    name = "AUDJPY"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    def _in_session(self) -> bool:
        h = datetime.now(ZoneInfo("UTC")).hour
        return 7 <= h < 20

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        ema_fast = compute_ema(df_m1, 9).iloc[-2]
        ema_slow = compute_ema(df_m1, 21).iloc[-2]
        rsi_m1 = compute_rsi(df_m1, 14).iloc[-2]
        macd, macd_sig = compute_macd(df_m1)

        hma_series = compute_hma(df_m5)
        hma_m5 = hma_series.iloc[-2]
        hma_m5_prev = hma_series.iloc[-3]

        ema_m15 = compute_ema(df_m15, 50).iloc[-2]
        price_m15 = df_m15["close"].iloc[-2]

        atr_series = compute_atr(df_m1)
        atr = atr_series.iloc[-2]
        volatilty_expansion = atr > atr_series.rolling(10).mean().iloc[-2]

        candle_body = abs(df_m1["close"].iloc[-2] - df_m1["open"].iloc[-2])
        is_spike = candle_body > (atr * 3)

        atr_m5_val = compute_atr_m5(df_m5)

        return Indicators(
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            rsi_m1=rsi_m1,
            macd=macd.iloc[-2],
            macd_sig=macd_sig.iloc[-2],
            hma_m5=hma_m5,
            hma_m5_prev=hma_m5_prev,
            trend_macro_up=price_m15 > ema_m15,
            volatilty_expansion=volatilty_expansion,
            is_spike=is_spike,
            atr_m5_val=atr_m5_val,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if not self._in_session():
            return False
        return (
            ind.ema_fast > ind.ema_slow
            and ind.macd > ind.macd_sig
            and ind.hma_m5 > ind.hma_m5_prev
            and ind.trend_macro_up
            and 38 < ind.rsi_m1 < 72
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def sell_condition(self, ind: Indicators) -> bool:
        if not self._in_session():
            return False
        return (
            ind.ema_fast < ind.ema_slow
            and ind.macd < ind.macd_sig
            and ind.hma_m5 < ind.hma_m5_prev
            and not ind.trend_macro_up
            and 28 < ind.rsi_m1 < 62
            and ind.volatilty_expansion
            and not ind.is_spike
        )

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        if ind.atr_m5_val <= 0.060:
            return 600, 800
        return None, None

    def get_log_details(self, ind: Indicators) -> str:
        return f"(ATR M5: {ind.atr_m5_val:.4f})"

    def get_log_header(self, ind: Indicators) -> str:
        details = self.get_log_details(ind)
        return f"S-I-G-N-A-L [{self.name}] | {details}"


class IchimokuXauStrategy(SignalStrategy):
    name = "ICHIMOKU"
    requires_m1 = False
    requires_m5 = False
    requires_m15 = False
    requires_h1 = True

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        tenkan, kijun, senkou_a, senkou_b, chikou = compute_ichimoku(df_h1)
        return Indicators(
            tenkan=tenkan.iloc[-2],
            kijun=kijun.iloc[-2],
            senkou_a=senkou_a.iloc[-2],
            senkou_b=senkou_b.iloc[-2],
            chikou=chikou.iloc[-2],
            chikou_prev=chikou.iloc[-3],
            price=df_h1["close"].iloc[-2],
        )

    def buy_condition(self, ind: Indicators) -> bool:
        above_cloud = ind.price > ind.senkou_a and ind.price > ind.senkou_b
        tk_bull = ind.tenkan > ind.kijun
        return above_cloud and tk_bull

    def sell_condition(self, ind: Indicators) -> bool:
        below_cloud = ind.price < ind.senkou_a and ind.price < ind.senkou_b
        tk_bear = ind.tenkan < ind.kijun
        return below_cloud and tk_bear

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return True

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return True

    def get_log_details(self, ind: Indicators) -> str:
        cloud_pos = "ABOVE" if ind.price > max(ind.senkou_a, ind.senkou_b) else "BELOW" if ind.price < min(ind.senkou_a, ind.senkou_b) else "INSIDE"
        return f"(T:{ind.tenkan:.1f} K:{ind.kijun:.1f} Cloud:{cloud_pos})"

    def get_log_header(self, ind: Indicators) -> str:
        details = self.get_log_details(ind)
        return f"S-I-G-N-A-L [{self.name}] | {details}"


# ─────────────────────── STRATEGY MAP ───────────────────────

class ScalperM1Strategy(SignalStrategy):
    name = "SCALPER_M1"
    requires_m1 = True
    requires_m5 = False
    requires_m15 = False
    requires_h1 = False

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        price = df_m1["close"].iloc[-2]
        ema21 = compute_ema(df_m1, 21).iloc[-2]
        atr = compute_atr(df_m1, 14).iloc[-2]
        rsi = compute_rsi(df_m1, 14).iloc[-2]
        return Indicators(
            price=price,
            ema21=ema21,
            lower=ema21 - 2 * atr,
            upper=ema21 + 2 * atr,
            rsi=rsi,
            atr=atr,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if ind.price is None or ind.ema21 is None or ind.rsi is None:
            return False
        return ind.price < ind.ema21 and ind.rsi < 35

    def sell_condition(self, ind: Indicators) -> bool:
        if ind.price is None or ind.ema21 is None or ind.rsi is None:
            return False
        return ind.price > ind.ema21 and ind.rsi > 65

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        return 120, 250  # default per EURUSD M1: 12 pips SL, 25 pips TP

    def get_log_details(self, ind: Indicators) -> str:
        if ind.price is None:
            return "(no data)"
        return f"(EMA21: {ind.ema21:.5f} L:{ind.lower:.5f} U:{ind.upper:.5f} RSI:{ind.rsi:.1f})"


class LondonBreakoutStrategy(SignalStrategy):
    """
    London Breakout — tradà il breakout del range asiatico all'apertura di Londra.
    Range: 00:00-07:00 UTC. Trading window: 07:00-11:00 UTC.
    Entry: M5 close fuori dal range + volume > 1.5x media.
    SL: centro del range. TP: 1.5x altezza range.
    """
    name = "LONDON_BREAKOUT"
    requires_m1 = False
    requires_m5 = True
    requires_m15 = False

    ASIAN_START = 0   # 00:00 UTC
    ASIAN_END = 7     # 07:00 UTC
    LONDON_START = 7  # 07:00 UTC
    LONDON_END = 11   # 11:00 UTC
    VOLUME_MULT = 1.5
    TP_RANGE_MULT = 1.5

    def _get_utc_hour(self) -> float:
        from datetime import datetime, timezone
        return datetime.now(timezone.utc).hour + datetime.now(timezone.utc).minute / 60

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        now_h = self._get_utc_hour()
        in_london = self.LONDON_START <= now_h < self.LONDON_END

        # ── Calcola il range asiatico da M5 (00:00-07:00 UTC di oggi) ──
        asian_high = None
        asian_low = None
        asian_range = 0
        if df_m5 is not None and len(df_m5) > 10:
            df = df_m5.copy()
            if "time" in df.columns:
                df["hour"] = df["time"].dt.hour
                asian_df = df[(df["hour"] >= self.ASIAN_START) & (df["hour"] < self.ASIAN_END)]
                if len(asian_df) >= 5:
                    asian_high = asian_df["high"].max()
                    asian_low = asian_df["low"].min()
                    asian_range = asian_high - asian_low

        # ── Volume: media ultimi 20 candele M5 ──
        vol_avg = 0
        vol_current = 0
        if df_m5 is not None and len(df_m5) > 20:
            vol_avg = df_m5["volume"].iloc[-20:-1].mean()
            vol_current = df_m5["volume"].iloc[-2]
        volume_ok = vol_current > (vol_avg * self.VOLUME_MULT) if vol_avg > 0 else False

        # ── ATR M5 per spike protection ──
        atr_m5 = 0
        if df_m5 is not None and len(df_m5) > 15:
            atr_m5 = compute_atr(df_m5, 14).iloc[-2]

        # ── Spike: candela body > 3x ATR ──
        candle_body = abs(df_m5["close"].iloc[-2] - df_m5["open"].iloc[-2]) if df_m5 is not None and len(df_m5) > 2 else 0
        is_spike = candle_body > (atr_m5 * 3) if atr_m5 > 0 else False

        # ── Prezzo corrente ──
        price = df_m5["close"].iloc[-2] if df_m5 is not None and len(df_m5) > 2 else 0

        return Indicators(
            asian_high=asian_high,
            asian_low=asian_low,
            asian_range=asian_range,
            in_london=in_london,
            volume_ok=volume_ok,
            atr_m5=atr_m5,
            is_spike=is_spike,
            price=price,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if not ind.in_london:
            return False
        if ind.asian_high is None or ind.asian_range <= 0:
            return False
        if ind.is_spike:
            return False
        if not ind.volume_ok:
            return False
        # Breakout sopra il range asiatico
        return ind.price > ind.asian_high

    def sell_condition(self, ind: Indicators) -> bool:
        if not ind.in_london:
            return False
        if ind.asian_low is None or ind.asian_range <= 0:
            return False
        if ind.is_spike:
            return False
        if not ind.volume_ok:
            return False
        # Breakout sotto il range asiatico
        return ind.price < ind.asian_low

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        if ind.asian_range <= 0:
            return 300, 500  # fallback
        # SL: distanza dal centro del range
        center = (ind.asian_high + ind.asian_low) / 2
        sl = int(abs(ind.price - center) * 100)
        sl = max(200, min(sl, 1500))
        # TP: 1.5x l'altezza del range
        tp = int(ind.asian_range * self.TP_RANGE_MULT * 100)
        tp = max(sl + 100, min(tp, 3000))
        return sl, tp

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        # Time-based exit: chiudi dopo 4h di posizione
        if (has_buy or has_sell) and getattr(ind, "position_age_seconds", 0) > 14400:
            return "close_buy" if has_buy else "close_sell"
        return None

    def get_log_details(self, ind: Indicators) -> str:
        ah = f"{ind.asian_high:.1f}" if ind.asian_high else "N/A"
        al = f"{ind.asian_low:.1f}" if ind.asian_low else "N/A"
        rng = f"{ind.asian_range:.1f}" if ind.asian_range else "0"
        return f"(Asian H:{ah} L:{al} Range:{rng} Vol:{'OK' if ind.volume_ok else '-'} London:{ind.in_london})"


# ─────────────────────── SUPER DM: Decision Model ───────────────────────

class SuperXauDecisionStrategy(SignalStrategy):
    """
    SUPER + Decision Model: stesso set di indicatori di SUPER, ma la decisione
    non è booleana — è un punteggio pesato multi-fattore con soglia di confidenza.
    Trade solo se score >= threshold (default 0.65).
    """
    name = "SUPER_DM"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    # Pesi dei fattori (somma = 1.0)
    W_MOMENTUM = 0.30
    W_TREND = 0.30
    W_VOLATILITY = 0.25
    W_RSI = 0.15

    THRESHOLD = 0.70

    def __init__(self, regime_filter=True, threshold=None):
        self.regime_filter = regime_filter
        if threshold is not None:
            self.THRESHOLD = threshold

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        # Identico a SUPER
        ema_fast = compute_ema(df_m1, 9).iloc[-2]
        ema_slow = compute_ema(df_m1, 21).iloc[-2]
        rsi_m1 = compute_rsi(df_m1, 14).iloc[-2]
        macd, macd_sig = compute_macd(df_m1)

        hma_series = compute_hma(df_m5)
        hma_m5 = hma_series.iloc[-2]
        hma_m5_prev = hma_series.iloc[-3]

        ema_m15_series = compute_ema(df_m15, 50)
        ema_m15 = ema_m15_series.iloc[-2]
        price_m15 = df_m15["close"].iloc[-2]

        atr_series = compute_atr(df_m1)
        atr = atr_series.iloc[-2]
        atr_prev_mean = atr_series.rolling(10).mean().shift(1).iloc[-2]
        volatility_expansion = atr > atr_prev_mean

        candle_body = abs(df_m1["close"].iloc[-2] - df_m1["open"].iloc[-2])
        is_spike = candle_body > (atr * 4)

        atr_m5_val = compute_atr_m5(df_m5)

        atr_m15_series = compute_atr(df_m15)
        atr_m15 = atr_m15_series.iloc[-2]
        atr_m15_pct = compute_rolling_percentile(atr_m15_series, REGIME_WINDOW).iloc[-2]
        ema_m15_prev = ema_m15_series.iloc[-10]
        if atr_m15 > 0 and pd.notna(atr_m15):
            trend_score = (ema_m15 - ema_m15_prev) / atr_m15
        else:
            trend_score = 0.0
        regime = compute_regime(atr_m15_pct, trend_score, is_spike)

        # ── Filtri: sweep, divergenza, squeeze, FVG ──
        sweep_n = 10
        if len(df_m1) > sweep_n + 2:
            window = df_m1.iloc[-(sweep_n + 2):-2]
            is_bearish_sweep = bool(df_m1["high"].iloc[-2] > window["high"].max() and df_m1["close"].iloc[-2] < window["high"].max())
            is_bullish_sweep = bool(df_m1["low"].iloc[-2] < window["low"].min() and df_m1["close"].iloc[-2] > window["low"].min())
        else:
            is_bearish_sweep = False
            is_bullish_sweep = False

        div_n = 6
        if len(df_m1) > div_n + 2:
            rsi_series = compute_rsi(df_m1, 14)
            p_now, p_prev = df_m1["close"].iloc[-2], df_m1["close"].iloc[-2 - div_n]
            r_now, r_prev = rsi_series.iloc[-2], rsi_series.iloc[-2 - div_n]
            is_bearish_divergence = bool(p_now > p_prev and r_now < r_prev)
            is_bullish_divergence = bool(p_now < p_prev and r_now > r_prev)
        else:
            is_bearish_divergence = False
            is_bullish_divergence = False

        atr_m15_pct_series = compute_rolling_percentile(atr_m15_series, REGIME_WINDOW)
        atr_m15_pct_prev = atr_m15_pct_series.iloc[-3]
        is_squeeze_release = bool(
            pd.notna(atr_m15_pct_prev) and pd.notna(atr_m15_pct)
            and atr_m15_pct_prev < 0.10 and atr_m15_pct > 0.10
        )

        fvg_n = 8
        if len(df_m1) > fvg_n + 4:
            recent = df_m1.iloc[-(fvg_n + 2):-2]
            price_now = df_m1["close"].iloc[-2]
            has_bearish_fvg_above = bool(((recent["low"].shift(2) > recent["high"]) & (recent["high"] > price_now)).any())
            has_bullish_fvg_below = bool(((recent["high"].shift(2) < recent["low"]) & (recent["low"] < price_now)).any())
        else:
            has_bearish_fvg_above = False
            has_bullish_fvg_below = False

        return Indicators(
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            rsi_m1=rsi_m1,
            macd=macd.iloc[-2],
            macd_sig=macd_sig.iloc[-2],
            hma_m5=hma_m5,
            hma_m5_prev=hma_m5_prev,
            trend_macro_up=price_m15 > ema_m15,
            volatilty_expansion=volatility_expansion,
            is_spike=is_spike,
            atr_m5_val=atr_m5_val,
            atr_m15_pct=atr_m15_pct,
            trend_score=trend_score,
            regime=regime,
            is_bearish_sweep=is_bearish_sweep,
            is_bullish_sweep=is_bullish_sweep,
            is_bearish_divergence=is_bearish_divergence,
            is_bullish_divergence=is_bullish_divergence,
            is_squeeze_release=is_squeeze_release,
            has_bearish_fvg_above=has_bearish_fvg_above,
            has_bullish_fvg_below=has_bullish_fvg_below,
        )

    # ── Scoring ──

    def _score_buy(self, ind: Indicators) -> tuple[float, dict]:
        """Ritorna (score 0..1, breakdown per fattore)."""
        breakdown = {}

        # 1. MOMENTUM (30%): MACD + RSI direzionale
        mom = 0.0
        if ind.macd > ind.macd_sig:
            mom += 0.5
        if 45 < ind.rsi_m1 < 80:
            mom += 0.5
        breakdown["momentum"] = mom

        # 2. TREND (30%): EMA cross + HMA + macro
        tr = 0.0
        if ind.ema_fast > ind.ema_slow:
            tr += 0.4
        if ind.hma_m5 > ind.hma_m5_prev:
            tr += 0.3
        if ind.trend_macro_up:
            tr += 0.3
        breakdown["trend"] = tr

        # 3. VOLATILITY (25%): ATR expansion + no spike + regime
        vol = 0.0
        if ind.volatilty_expansion:
            vol += 0.4
        if not ind.is_spike:
            vol += 0.3
        if not self.regime_filter or regime_ok(ind.regime):
            vol += 0.3
        breakdown["volatility"] = vol

        # 4. RSI POSITION (15%): non overbought
        rsi_hi = 80 if ind.regime == "TREND" else 70
        if 45 < ind.rsi_m1 < rsi_hi:
            rsi_s = 1.0
        elif 40 < ind.rsi_m1 <= 45 or rsi_hi <= ind.rsi_m1 < rsi_hi + 10:
            rsi_s = 0.5
        else:
            rsi_s = 0.0
        breakdown["rsi"] = rsi_s

        score = (
            self.W_MOMENTUM * breakdown["momentum"]
            + self.W_TREND * breakdown["trend"]
            + self.W_VOLATILITY * breakdown["volatility"]
            + self.W_RSI * breakdown["rsi"]
        )
        return score, breakdown

    def _score_sell(self, ind: Indicators) -> tuple[float, dict]:
        """Ritorna (score 0..1, breakdown per fattore)."""
        breakdown = {}

        # 1. MOMENTUM (30%)
        mom = 0.0
        if ind.macd < ind.macd_sig:
            mom += 0.5
        if 20 < ind.rsi_m1 < 55:
            mom += 0.5
        breakdown["momentum"] = mom

        # 2. TREND (30%)
        tr = 0.0
        if ind.ema_fast < ind.ema_slow:
            tr += 0.4
        if ind.hma_m5 < ind.hma_m5_prev:
            tr += 0.3
        if not ind.trend_macro_up:
            tr += 0.3
        breakdown["trend"] = tr

        # 3. VOLATILITY (25%)
        vol = 0.0
        if ind.volatilty_expansion:
            vol += 0.4
        if not ind.is_spike:
            vol += 0.3
        if not self.regime_filter or regime_ok(ind.regime):
            vol += 0.3
        breakdown["volatility"] = vol

        # 4. RSI POSITION (15%): non oversold
        rsi_lo = 25 if ind.regime == "TREND" else 30
        if rsi_lo < ind.rsi_m1 < 55:
            rsi_s = 1.0
        elif rsi_lo - 10 < ind.rsi_m1 <= rsi_lo or 55 <= ind.rsi_m1 < 60:
            rsi_s = 0.5
        else:
            rsi_s = 0.0
        breakdown["rsi"] = rsi_s

        score = (
            self.W_MOMENTUM * breakdown["momentum"]
            + self.W_TREND * breakdown["trend"]
            + self.W_VOLATILITY * breakdown["volatility"]
            + self.W_RSI * breakdown["rsi"]
        )
        return score, breakdown

    # ── Override condizioni ──

    def buy_condition(self, ind: Indicators) -> bool:
        if getattr(ind, "is_bearish_sweep", False):
            return False
        if getattr(ind, "is_bearish_divergence", False):
            return False
        if getattr(ind, "has_bearish_fvg_above", False):
            return False
        score, _ = self._score_buy(ind)
        ind._dm_score = score
        ind._dm_breakdown = _
        return score >= self.THRESHOLD

    def sell_condition(self, ind: Indicators) -> bool:
        if getattr(ind, "is_bullish_sweep", False):
            return False
        if getattr(ind, "is_bullish_divergence", False):
            return False
        if getattr(ind, "has_bullish_fvg_below", False):
            return False
        score, _ = self._score_sell(ind)
        ind._dm_score = score
        ind._dm_breakdown = _
        return score >= self.THRESHOLD

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        regime = getattr(ind, "regime", "NORMAL")
        if not regime_ok(regime):
            return None, None
        atr = ind.atr_m5_val
        if atr <= 0:
            return None, None
        if regime == "TREND":
            sl_f, tp_f = 2.0, 3.0
        else:
            sl_f, tp_f = 1.5, 2.2
        sl = int(atr * sl_f * 100)
        tp = int(atr * tp_f * 100)
        sl = max(500, min(sl, 2000))
        tp = max(sl + 100, min(tp, 3000))
        return sl, tp

    def get_log_details(self, ind: Indicators) -> str:
        atr = ind.atr_m5_val
        regime = getattr(ind, 'regime', 'NORMAL')
        sl_dyn = getattr(ind, '_final_sl', None)
        tp_dyn = getattr(ind, '_final_tp', None)
        if sl_dyn is None:
            if atr > 0:
                sl_f, tp_f = (2.0, 3.0) if regime == "TREND" else (1.5, 2.2)
                sl_dyn = max(500, min(int(atr * sl_f * 100), 2000))
                tp_dyn = max(sl_dyn + 100, min(int(atr * tp_f * 100), 3000))
            else:
                sl_dyn, tp_dyn = 0, 0
        score = getattr(ind, "_dm_score", None)
        bd = getattr(ind, "_dm_breakdown", None)
        if score is not None and bd:
            score_str = f" SCORE:{score:.2f} [M:{bd['momentum']:.1f} T:{bd['trend']:.1f} V:{bd['volatility']:.1f} R:{bd['rsi']:.1f}]"
        else:
            score_str = ""
        flags = ""
        if getattr(ind, "is_bearish_sweep", False):
            flags += " SWEEP↓"
        elif getattr(ind, "is_bullish_sweep", False):
            flags += " SWEEP↑"
        if getattr(ind, "is_bearish_divergence", False):
            flags += " DIV↓"
        elif getattr(ind, "is_bullish_divergence", False):
            flags += " DIV↑"
        if getattr(ind, "is_squeeze_release", False):
            flags += " SQUEEZE"
        if getattr(ind, "has_bearish_fvg_above", False):
            flags += " FVG↓"
        elif getattr(ind, "has_bullish_fvg_below", False):
            flags += " FVG↑"
        return f"(ATR:{atr:.1f} SL:{sl_dyn} TP:{tp_dyn} REG:{regime}{score_str}{flags})"


class SuperXauAdaptiveStrategy(SignalStrategy):
    """SUPER_ADAPTIVE — SUPER con parametri per-trader, score continuo e contesto.

    NON modifica SUPER: classe nuova, registrata con un nome nuovo. La logica
    pura sta in ``super_adaptive_core`` e viene usata sia qui sia nel backtest.
    """

    name = "SUPER_ADAPTIVE"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True
    backtest_custom_indicators = True
    needs_account_equity = True
    quiet_holds = True

    def __init__(self, params=None):
        # Configurazione di base: può essere sovrascritta per singolo trader
        # da run_signal_logic() tramite trader.strategy_params.
        self.base_params = AdaptiveParams.from_dict(params)

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        core = compute_adaptive_indicators(df_m1, df_m5, df_m15, self.base_params, shift=2)

        # ── Filtri: sweep, divergenza, squeeze, FVG ──
        sweep_n = 10
        if len(df_m1) > sweep_n + 2:
            window = df_m1.iloc[-(sweep_n + 2):-2]
            is_bearish_sweep = bool(df_m1["high"].iloc[-2] > window["high"].max() and df_m1["close"].iloc[-2] < window["high"].max())
            is_bullish_sweep = bool(df_m1["low"].iloc[-2] < window["low"].min() and df_m1["close"].iloc[-2] > window["low"].min())
        else:
            is_bearish_sweep = False
            is_bullish_sweep = False

        div_n = 6
        if len(df_m1) > div_n + 2:
            rsi_series = compute_rsi(df_m1, 14)
            p_now, p_prev = df_m1["close"].iloc[-2], df_m1["close"].iloc[-2 - div_n]
            r_now, r_prev = rsi_series.iloc[-2], rsi_series.iloc[-2 - div_n]
            is_bearish_divergence = bool(p_now > p_prev and r_now < r_prev)
            is_bullish_divergence = bool(p_now < p_prev and r_now > r_prev)
        else:
            is_bearish_divergence = False
            is_bullish_divergence = False

        atr_m15_series = compute_atr(df_m15)
        atr_m15_pct_series = compute_rolling_percentile(atr_m15_series, REGIME_WINDOW)
        atr_m15_pct_prev = atr_m15_pct_series.iloc[-3]
        is_squeeze_release = bool(
            pd.notna(atr_m15_pct_prev) and pd.notna(core["atr_pct"])
            and atr_m15_pct_prev < 0.10 and core["atr_pct"] > 0.10
        )

        fvg_n = 8
        if len(df_m1) > fvg_n + 4:
            recent = df_m1.iloc[-(fvg_n + 2):-2]
            price_now = df_m1["close"].iloc[-2]
            has_bearish_fvg_above = bool(((recent["low"].shift(2) > recent["high"]) & (recent["high"] > price_now)).any())
            has_bullish_fvg_below = bool(((recent["high"].shift(2) < recent["low"]) & (recent["low"] < price_now)).any())
        else:
            has_bearish_fvg_above = False
            has_bullish_fvg_below = False

        return Indicators(
            ema_fast=core["ema_fast"],
            ema_slow=core["ema_slow"],
            rsi_m1=core["rsi"],
            rsi=core["rsi"],
            macd=core["macd"],
            macd_sig=core["macd_sig"],
            hma_m5=core["hma"],
            hma_m5_prev=core["hma_prev"],
            trend_macro_up=core["macro_up"],
            volatilty_expansion=core["expansion"],
            is_spike=core["is_spike"],
            atr_m5_val=core["atr_m5"],
            atr_m1=core["atr_m1"],
            atr_m15_pct=core["atr_pct"],
            trend_score=core["trend_score"],
            regime=core["regime"],
            session_label=get_current_session(),
            _adaptive_core=core,
            _adaptive_base=self.base_params,
            adaptive_override_managed=True,
            _adaptive_state=None,
            is_bearish_sweep=is_bearish_sweep,
            is_bullish_sweep=is_bullish_sweep,
            is_bearish_divergence=is_bearish_divergence,
            is_bullish_divergence=is_bullish_divergence,
            is_squeeze_release=is_squeeze_release,
            has_bearish_fvg_above=has_bearish_fvg_above,
            has_bullish_fvg_below=has_bullish_fvg_below,
        )

    def prepare_signal_context(self, ind, session_label=None, state=None,
                               agent_params=None, equity=None):
        """Risolve parametri finali e score. Chiamata dal live e dal backtest."""
        core = ind._adaptive_core
        eff, ctx = effective_params(
            ind._adaptive_base,
            session_label or getattr(ind, "session_label", None) or get_current_session(),
            core,
            agent_params,
        )
        ind._adaptive_eff = eff
        ind._adaptive_ctx = ctx
        ind._adaptive_session = session_label or getattr(ind, "session_label", None)
        ind._adaptive_state = state if state is not None else {}
        ind._adaptive_equity = equity
        ind._adaptive_config_version = eff.config_version
        ind._adaptive_agent_params = agent_params or {}

        for direction in ("buy", "sell"):
            score, breakdown = compute_score(core, direction, eff)
            setattr(ind, f"_adaptive_score_{direction}", score)
            setattr(ind, f"_adaptive_bd_{direction}", breakdown)

        try:
            bar_id = int(pd.Timestamp(core.get("bar_time")).timestamp() // 60)
        except Exception:
            counter_state = ind._adaptive_state
            counter_state["_bar_counter"] = int(counter_state.get("_bar_counter", 0)) + 1
            bar_id = counter_state["_bar_counter"]
        ind._adaptive_bar_id = bar_id
        return ind

    def _context(self, ind):
        if getattr(ind, "_adaptive_state", None) is None:
            self.prepare_signal_context(ind, getattr(ind, "session_label", None), {})
        return ind._adaptive_eff, ind._adaptive_ctx

    def _decide(self, ind, direction: str) -> bool:
        eff, ctx = self._context(ind)
        score = float(getattr(ind, f"_adaptive_score_{direction}", 0.0) or 0.0)
        breakdown = getattr(ind, f"_adaptive_bd_{direction}", {}) or {}
        ind._adaptive_score = score
        ind._adaptive_breakdown = breakdown
        ind._adaptive_direction = direction

        state = ind._adaptive_state
        score_history_update(state, direction, score, eff.hysteresis_bars)
        if score >= eff.min_score_to_trigger:
            trigger_register(state, direction, ind._adaptive_bar_id)

        stable = hysteresis_ok(
            state, direction, eff.score_threshold,
            eff.hysteresis_bars, eff.hysteresis_hits,
        )
        fresh = trigger_fresh(state, direction, ind._adaptive_bar_id, eff.expiry_bars)
        allowed = bool(ctx.get("allow_entry", True)) and entry_regime_ok(ind.regime)
        ok = bool(allowed and score >= eff.score_threshold and stable and fresh)

        sl, tp = dynamic_sl_tp(ind._adaptive_core, eff)
        multiplier = size_multiplier(score, eff, 1.0)
        order_volume = risk_based_lot(getattr(ind, "_adaptive_equity", None), sl, eff)

        # Valori per direzione: buy_condition e sell_condition vengono
        # valutati entrambi nel backtest, quindi i campi generici verrebbero
        # sovrascritti dalla direzione sbagliata.
        setattr(ind, f"_volume_multiplier_{direction}", multiplier)
        setattr(ind, f"_order_volume_{direction}", order_volume)
        setattr(ind, f"_adaptive_sl_{direction}", sl)
        setattr(ind, f"_adaptive_tp_{direction}", tp)
        ind._volume_multiplier = multiplier
        ind._order_volume = order_volume
        ind._adaptive_sl = sl
        ind._adaptive_tp = tp
        return ok

    def buy_condition(self, ind) -> bool:
        if getattr(ind, "is_bearish_sweep", False):
            return False
        if getattr(ind, "is_bearish_divergence", False):
            return False
        if getattr(ind, "has_bearish_fvg_above", False):
            return False
        return self._decide(ind, "buy")

    def sell_condition(self, ind) -> bool:
        if getattr(ind, "is_bullish_sweep", False):
            return False
        if getattr(ind, "is_bullish_divergence", False):
            return False
        if getattr(ind, "has_bullish_fvg_below", False):
            return False
        return self._decide(ind, "sell")

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False

    def get_dynamic_sl_tp(self, ind):
        eff, _ = self._context(ind)
        return dynamic_sl_tp(ind._adaptive_core, eff)

    def get_log_details(self, ind) -> str:
        eff, ctx = self._context(ind)
        score = getattr(ind, "_adaptive_score", None)
        if score is None:
            score = max(
                float(getattr(ind, "_adaptive_score_buy", 0.0) or 0.0),
                float(getattr(ind, "_adaptive_score_sell", 0.0) or 0.0),
            )
        bd = getattr(ind, "_adaptive_breakdown", {}) or {}
        sl_dyn = getattr(ind, "_final_sl", None) or getattr(ind, "_adaptive_sl", 0)
        tp_dyn = getattr(ind, "_final_tp", None) or getattr(ind, "_adaptive_tp", 0)
        atr = ind._adaptive_core["atr_m5"]
        parts = [
            f"SCORE:{score:.2f}",
            f"TH:{eff.score_threshold:.2f}",
            f"REG:{ind.regime}",
            f"SESS:{getattr(ind, '_adaptive_session', '-')}",
            f"ATR:{atr:.1f}",
            f"SL:{sl_dyn}",
            f"TP:{tp_dyn}",
            f"VOL:{getattr(ind, '_volume_multiplier', 1.0):.2f}",
            f"CFG:{eff.config_version}",
        ]
        if bd:
            parts.append(
                "F:[M:{:.1f} T:{:.1f} V:{:.1f} R:{:.1f}]".format(
                    bd.get("momentum", 0), bd.get("trend", 0),
                    bd.get("volatility", 0), bd.get("rsi", 0),
                )
            )
        if getattr(ind, "_adaptive_agent_params", None):
            parts.append("ADAPT")
        if getattr(ind, "is_bearish_sweep", False):
            parts.append("SWEEP↓")
        elif getattr(ind, "is_bullish_sweep", False):
            parts.append("SWEEP↑")
        if getattr(ind, "is_bearish_divergence", False):
            parts.append("DIV↓")
        elif getattr(ind, "is_bullish_divergence", False):
            parts.append("DIV↑")
        if getattr(ind, "is_squeeze_release", False):
            parts.append("SQUEEZE")
        if getattr(ind, "has_bearish_fvg_above", False):
            parts.append("FVG↓")
        elif getattr(ind, "has_bullish_fvg_below", False):
            parts.append("FVG↑")
        return "(" + " ".join(parts) + ")"


class SessionBreakStrategy(SignalStrategy):
    """SESSION_BREAK: breakout del high/low della sessione precedente.
    Multi-symbol (XAUUSD, EURUSD, GBPUSD, GBPJPY, AUDJPY, MSFT, NVDA).
    - Sessioni forex: ASIA 00-07 UTC, LONDON 07-13 UTC, NY 13-21 UTC
    - Sessioni stock: precedente giorno (9:30-16:00 ET)
    - Entry: M5 chiude oltre il livello + volume > 1.5× media
    - SL: centro del range precedente
    - TP: 1.5× altezza range
    """
    name = "SESSION_BREAK"
    requires_m1 = False
    requires_m5 = True
    requires_m15 = False

    # Sessioni in UTC (ore)
    SESSIONS = {
        "ASIA": (0, 7),
        "LONDON": (7, 13),
        "NY": (13, 21),
    }

    def _get_current_and_prev_session(self, now_utc):
        """Ritorna (current_session_name, prev_session_start, prev_session_end) in UTC."""
        h = now_utc.hour
        for name, (start, end) in self.SESSIONS.items():
            if start <= h < end:
                # Sessione precedente
                sessions_list = list(self.SESSIONS.items())
                idx = sessions_list.index((name, (start, end)))
                prev_name, (prev_start, prev_end) = sessions_list[idx - 1]
                return name, prev_start, prev_end
        return None, None, None

    def _is_stock_symbol(self, symbol):
        return symbol in ("MSFT", "MSFT.NAS", "NVDA", "NVDA.NAS")

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        df = df_m5
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)

        prev_high = None
        prev_low = None
        session_name = None

        # Per stock: sessione precedente = giorno precedente 9:30-16:00 ET
        # Per forex: sessione precedente basata su ASIA/LONDON/NY
        if hasattr(self, "_current_symbol") and self._is_stock_symbol(self._current_symbol):
            # Stock: prendi il range del giorno precedente
            if len(df) > 78:  # 78 candele M5 = 6.5h
                prev_day = df.iloc[-156:-78]  # giorno precedente approssimato
                if len(prev_day) > 0:
                    prev_high = prev_day["high"].max()
                    prev_low = prev_day["low"].min()
                    session_name = "PREV_DAY"
        else:
            # Forex: sessione precedente
            cur_name, prev_start, prev_end = self._get_current_and_prev_session(now_utc)
            if cur_name and prev_start is not None:
                session_name = cur_name
                # df["time"] è già datetime
                df_time = df["time"]
                today = now_utc.replace(minute=0, second=0, microsecond=0)
                prev_start_dt = today.replace(hour=prev_start)
                prev_end_dt = today.replace(hour=prev_end)
                if prev_end <= prev_start:
                    prev_end_dt = prev_end_dt + timedelta(days=1)
                mask = (df_time >= prev_start_dt) & (df_time < prev_end_dt)
                session_df = df[mask]
                if len(session_df) > 0:
                    prev_high = session_df["high"].max()
                    prev_low = session_df["low"].min()

        # Volume
        volume_avg = df["tick_volume"].rolling(20).mean().iloc[-1]
        volume_now = df["tick_volume"].iloc[-1]
        volume_ok = volume_now > volume_avg * 1.5 if volume_avg > 0 else False

        # ATR M5 per SL/TP
        prev_close = df["close"].shift(1)
        tr = df.apply(lambda r: max(
            r["high"] - r["low"],
            abs(r["high"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
            abs(r["low"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
        ), axis=1)
        atr_m5 = tr.rolling(14).mean().iloc[-1]

        price = df["close"].iloc[-1]
        range_height = (prev_high - prev_low) if (prev_high and prev_low) else 0
        range_mid = (prev_high + prev_low) / 2 if (prev_high and prev_low) else 0

        return Indicators(
            price=price,
            prev_high=prev_high,
            prev_low=prev_low,
            range_height=range_height,
            range_mid=range_mid,
            session_name=session_name,
            volume_ok=volume_ok,
            atr_m5=atr_m5,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if ind.prev_high is None or ind.prev_low is None:
            return False
        return (
            ind.price > ind.prev_high
            and ind.volume_ok
            and ind.range_height > 0
        )

    def sell_condition(self, ind: Indicators) -> bool:
        if ind.prev_high is None or ind.prev_low is None:
            return False
        return (
            ind.price < ind.prev_low
            and ind.volume_ok
            and ind.range_height > 0
        )

    def get_dynamic_sl_tp(self, ind: Indicators):
        if ind.range_height <= 0:
            return None, None
        sl_pts = int(ind.range_height * 0.5 * 100)
        tp_pts = int(ind.range_height * 1.5 * 100)
        sl_pts = max(100, min(sl_pts, 2000))
        tp_pts = max(sl_pts + 100, min(tp_pts, 4000))
        return sl_pts, tp_pts

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        # Time exit: 2h max (i breakout dovrebbero essere veloci)
        if (has_buy or has_sell) and getattr(ind, "position_age_seconds", 0) > 7200:
            return "close_buy" if has_buy else "close_sell"
        return None

    def get_log_details(self, ind: Indicators) -> str:
        ph = f"{ind.prev_high:.2f}" if ind.prev_high else "N/A"
        pl = f"{ind.prev_low:.2f}" if ind.prev_low else "N/A"
        sess = ind.session_name or "?"
        return f"(SESS:{sess} H:{ph} L:{pl} Range:{ind.range_height:.2f} VOL:{'✓' if ind.volume_ok else '✗'})"

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False


class AutoStrategy(SignalStrategy):
    """AUTO: regime router — delega alla strategia ottimale in base al regime.
    - TREND forte (ATR pct > 60 + ADX-like) → SUPER
    - RANGE (ATR pct < 35) → Mean Reversion VWAP
    - VOL EXPANSION (ATR pct 35-60 + breakout) → SESSION_BREAK
    - NEWS / CALM → HOLD (no trade)
    """
    name = "AUTO"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        # ATR percentile M15 (0-100)
        prev_close = df_m15["close"].shift(1)
        tr = df_m15.apply(lambda r: max(
            r["high"] - r["low"],
            abs(r["high"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
            abs(r["low"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
        ), axis=1)
        atr_series = tr.rolling(14).mean()
        atr_now = atr_series.iloc[-1]
        atr_pct = (atr_series.rolling(50).rank(pct=True).iloc[-1] * 100) if len(atr_series) > 50 else 50.0

        # Trend strength: EMA20 vs EMA50 distance / ATR
        ema20 = compute_ema(df_m15, 20).iloc[-1]
        ema50 = compute_ema(df_m15, 50).iloc[-1]
        trend_dist = abs(ema20 - ema50) / atr_now if atr_now > 0 else 0
        trend_dir = 1 if ema20 > ema50 else -1

        # VWAP M5 (session approximation: last 78 candles)
        df_vwap = df_m5.iloc[-min(78, len(df_m5)):]
        tp = (df_vwap["high"] + df_vwap["low"] + df_vwap["close"]) / 3
        vol = df_vwap["tick_volume"]
        vwap = (tp * vol).sum() / vol.sum() if vol.sum() > 0 else df_m5["close"].iloc[-1]

        # RSI M5
        rsi_m5 = compute_rsi(df_m5, 14).iloc[-1]

        # ATR M5
        prev_close_m5 = df_m5["close"].shift(1)
        tr_m5 = df_m5.apply(lambda r: max(
            r["high"] - r["low"],
            abs(r["high"] - prev_close_m5[r.name]) if pd.notna(prev_close_m5[r.name]) else r["high"] - r["low"],
            abs(r["low"] - prev_close_m5[r.name]) if pd.notna(prev_close_m5[r.name]) else r["high"] - r["low"],
        ), axis=1)
        atr_m5 = tr_m5.rolling(14).mean().iloc[-1]

        # Session high/low (per SESSION_BREAK delegation)
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        sessions = [("ASIA", 0, 7), ("LONDON", 7, 13), ("NY", 13, 21)]
        prev_high, prev_low = None, None
        h = now_utc.hour
        for i, (name, start, end) in enumerate(sessions):
            if start <= h < end:
                prev_name, prev_start, prev_end = sessions[i - 1]
                today = now_utc.replace(minute=0, second=0, microsecond=0)
                prev_start_dt = today.replace(hour=prev_start)
                prev_end_dt = today.replace(hour=prev_end)
                df_time = df_m5["time"]
                mask = (df_time >= prev_start_dt) & (df_time < prev_end_dt)
                sess_df = df_m5[mask]
                if len(sess_df) > 0:
                    prev_high = sess_df["high"].max()
                    prev_low = sess_df["low"].min()
                break

        # Volume M5
        volume_avg = df_m5["tick_volume"].rolling(20).mean().iloc[-1]
        volume_now = df_m5["tick_volume"].iloc[-1]
        volume_ok = volume_now > volume_avg * 1.3 if volume_avg > 0 else False

        price = df_m5["close"].iloc[-1]

        # Regime classification
        if atr_pct > 60 and trend_dist > 1.0:
            regime = "TREND"
        elif atr_pct < 35:
            regime = "RANGE"
        elif atr_pct >= 35 and atr_pct <= 60:
            regime = "TRANSITION"
        else:
            regime = "TREND"

        return Indicators(
            price=price,
            atr_pct=atr_pct,
            atr_m5=atr_m5,
            trend_dist=trend_dist,
            trend_dir=trend_dir,
            vwap=vwap,
            rsi_m5=rsi_m5,
            prev_high=prev_high,
            prev_low=prev_low,
            volume_ok=volume_ok,
            regime=regime,
            ema20_m15=ema20,
            ema50_m15=ema50,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        if ind.regime == "TREND":
            # Delega a SUPER: EMA9>EMA21 M1 + trend M15 up
            return (
                ind.trend_dir > 0
                and ind.price > ind.vwap
                and 45 < ind.rsi_m5 < 70
                and ind.volume_ok
            )
        elif ind.regime == "RANGE":
            # Mean reversion: prezzo sotto VWAP + RSI oversold → buy
            return (
                ind.price < ind.vwap
                and ind.rsi_m5 < 35
                and ind.volume_ok
            )
        elif ind.regime == "TRANSITION":
            # SESSION_BREAK: breakout del range precedente
            if ind.prev_high is None:
                return False
            return (
                ind.price > ind.prev_high
                and ind.volume_ok
            )
        return False

    def sell_condition(self, ind: Indicators) -> bool:
        if ind.regime == "TREND":
            return (
                ind.trend_dir < 0
                and ind.price < ind.vwap
                and 30 < ind.rsi_m5 < 55
                and ind.volume_ok
            )
        elif ind.regime == "RANGE":
            return (
                ind.price > ind.vwap
                and ind.rsi_m5 > 65
                and ind.volume_ok
            )
        elif ind.regime == "TRANSITION":
            if ind.prev_low is None:
                return False
            return (
                ind.price < ind.prev_low
                and ind.volume_ok
            )
        return False

    def get_dynamic_sl_tp(self, ind: Indicators):
        atr = ind.atr_m5
        if atr <= 0:
            return 150, 300
        if ind.regime == "TREND":
            sl = max(150, int(atr * 2.0 * 100))
            tp = max(sl + 100, int(atr * 3.0 * 100))
        elif ind.regime == "RANGE":
            sl = max(100, int(atr * 1.2 * 100))
            tp = max(sl + 50, int(atr * 1.8 * 100))
        else:
            # TRANSITION: basato su range height
            if ind.prev_high and ind.prev_low:
                rh = ind.prev_high - ind.prev_low
                sl = max(100, int(rh * 0.5 * 100))
                tp = max(sl + 100, int(rh * 1.5 * 100))
            else:
                sl = max(150, int(atr * 1.5 * 100))
                tp = max(sl + 100, int(atr * 2.5 * 100))
        sl = min(sl, 2000)
        tp = min(tp, 4000)
        return sl, tp

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        # Time exit: 1h per TREND, 30min per RANGE, 2h per TRANSITION
        max_age = {"TREND": 3600, "RANGE": 1800, "TRANSITION": 7200}.get(ind.regime, 3600)
        if (has_buy or has_sell) and getattr(ind, "position_age_seconds", 0) > max_age:
            return "close_buy" if has_buy else "close_sell"
        return None

    def get_log_details(self, ind: Indicators) -> str:
        return (f"(REGIME:{ind.regime} ATR%:{ind.atr_pct:.0f} "
                f"Trend:{ind.trend_dir:+.0f} RSI:{ind.rsi_m5:.1f} "
                f"VWAP:{ind.vwap:.2f} VOL:{'✓' if ind.volume_ok else '✗'})")

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False


class AutoVoteStrategy(SignalStrategy):
    """AUTO_VOTE: confluence voting — richiede 2+ strategie concordi.
    Votanti:
      1. TREND: EMA9>EMA21 M5 + HMA slope + trend M15 (logica SUPER semplificata)
      2. BREAKOUT: prezzo oltre prev session high/low + volume
      3. MEAN_REV: prezzo oltre VWAP di 1.5×ATR + RSI estremo
    Se 2+ votano BUY → BUY. Se 2+ votano SELL → SELL. Altrimenti HOLD.
    """
    name = "AUTO_VOTE"
    requires_m1 = False
    requires_m5 = True
    requires_m15 = True

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        df = df_m5

        # ── Voto 1: TREND (logica SUPER semplificata) ──
        ema9 = compute_ema(df, 9).iloc[-1]
        ema21 = compute_ema(df, 21).iloc[-1]
        hma_series = compute_hma(df)
        hma_slope = hma_series.iloc[-1] - hma_series.iloc[-4]
        ema50_m15 = compute_ema(df_m15, 50).iloc[-1]
        price_m15 = df_m15["close"].iloc[-1]
        trend_m15_up = price_m15 > ema50_m15
        trend_m15_down = price_m15 < ema50_m15

        # ── Voto 2: BREAKOUT (prev session high/low) ──
        now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
        sessions = [("ASIA", 0, 7), ("LONDON", 7, 13), ("NY", 13, 21)]
        prev_high, prev_low = None, None
        h = now_utc.hour
        for i, (name, start, end) in enumerate(sessions):
            if start <= h < end:
                prev_start, prev_end = sessions[i - 1][1], sessions[i - 1][2]
                today = now_utc.replace(minute=0, second=0, microsecond=0)
                prev_start_dt = today.replace(hour=prev_start)
                prev_end_dt = today.replace(hour=prev_end)
                df_time = df["time"]
                mask = (df_time >= prev_start_dt) & (df_time < prev_end_dt)
                sess_df = df[mask]
                if len(sess_df) > 0:
                    prev_high = sess_df["high"].max()
                    prev_low = sess_df["low"].min()
                break

        # ── Voto 3: MEAN REVERSION (VWAP + RSI estremo) ──
        df_vwap = df.iloc[-min(78, len(df)):]
        tp = (df_vwap["high"] + df_vwap["low"] + df_vwap["close"]) / 3
        vol = df_vwap["tick_volume"]
        vwap = (tp * vol).sum() / vol.sum() if vol.sum() > 0 else df["close"].iloc[-1]
        rsi = compute_rsi(df, 14).iloc[-1]

        # ATR M5
        prev_close = df["close"].shift(1)
        tr = df.apply(lambda r: max(
            r["high"] - r["low"],
            abs(r["high"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
            abs(r["low"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
        ), axis=1)
        atr = tr.rolling(14).mean().iloc[-1]

        # Volume
        volume_avg = df["tick_volume"].rolling(20).mean().iloc[-1]
        volume_now = df["tick_volume"].iloc[-1]
        volume_ok = volume_now > volume_avg * 1.3 if volume_avg > 0 else False

        price = df["close"].iloc[-1]

        # ── Calcolo voti ──
        # Voto TREND: BUY se EMA9>EMA21 + HMA up + trend M15 up
        trend_buy = ema9 > ema21 and hma_slope > 0 and trend_m15_up
        trend_sell = ema9 < ema21 and hma_slope < 0 and trend_m15_down

        # Voto BREAKOUT: BUY se price > prev_high + volume, SELL se price < prev_low + volume
        breakout_buy = prev_high is not None and price > prev_high and volume_ok
        breakout_sell = prev_low is not None and price < prev_low and volume_ok

        # Voto MEAN_REV: BUY se price < VWAP - 1.5×ATR + RSI < 35, SELL se price > VWAP + 1.5×ATR + RSI > 65
        mr_buy = price < (vwap - atr * 1.5) and rsi < 35
        mr_sell = price > (vwap + atr * 1.5) and rsi > 65

        # Conteggio voti
        buy_votes = sum([trend_buy, breakout_buy, mr_buy])
        sell_votes = sum([trend_sell, breakout_sell, mr_sell])

        return Indicators(
            price=price,
            atr=atr,
            vwap=vwap,
            rsi=rsi,
            buy_votes=buy_votes,
            sell_votes=sell_votes,
            trend_buy=trend_buy,
            trend_sell=trend_sell,
            breakout_buy=breakout_buy,
            breakout_sell=breakout_sell,
            mr_buy=mr_buy,
            mr_sell=mr_sell,
            volume_ok=volume_ok,
            prev_high=prev_high,
            prev_low=prev_low,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        return ind.buy_votes >= 2

    def sell_condition(self, ind: Indicators) -> bool:
        return ind.sell_votes >= 2

    def get_dynamic_sl_tp(self, ind: Indicators):
        atr = ind.atr
        if atr <= 0:
            return 150, 300
        # Confluence = più confidence → SL leggermente più ampio per dare spazio
        sl = max(150, int(atr * 2.0 * 100))
        tp = max(sl + 100, int(atr * 3.0 * 100))
        sl = min(sl, 2000)
        tp = min(tp, 4000)
        return sl, tp

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        # Time exit: 1h (confluence trade dovrebbero essere direzionali)
        if (has_buy or has_sell) and getattr(ind, "position_age_seconds", 0) > 3600:
            return "close_buy" if has_buy else "close_sell"
        return None

    def get_log_details(self, ind: Indicators) -> str:
        votes = []
        if ind.trend_buy: votes.append("T↑")
        if ind.trend_sell: votes.append("T↓")
        if ind.breakout_buy: votes.append("B↑")
        if ind.breakout_sell: votes.append("B↓")
        if ind.mr_buy: votes.append("M↑")
        if ind.mr_sell: votes.append("M↓")
        vote_str = " ".join(votes) if votes else "none"
        return (f"(VOTI:{vote_str} B:{ind.buy_votes} S:{ind.sell_votes} "
                f"RSI:{ind.rsi:.1f} ATR:{ind.atr:.2f})")

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False


class AutoReversalStrategy(SignalStrategy):
    """AUTO_REVERSAL: sfrutta il disaccordo tra TREND e MEAN REVERSION.
    Quando il trend dice SELL ma la mean-reversion dice BUY (oversold) → reversal BUY (fade il downtrend).
    Quando il trend dice BUY ma la mean-reversion dice SELL (overbought) → reversal SELL (fade l'uptrend).
    Entrata nella direzione della mean-reversion (contrarian).
    """
    name = "AUTO_REVERSAL"
    requires_m1 = False
    requires_m5 = True
    requires_m15 = True

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        df = df_m5

        # ── TREND (stessa logica di AUTO_VOTE) ──
        ema9 = compute_ema(df, 9).iloc[-1]
        ema21 = compute_ema(df, 21).iloc[-1]
        hma_series = compute_hma(df)
        hma_slope = hma_series.iloc[-1] - hma_series.iloc[-4]
        ema50_m15 = compute_ema(df_m15, 50).iloc[-1]
        price_m15 = df_m15["close"].iloc[-1]
        trend_m15_up = price_m15 > ema50_m15
        trend_m15_down = price_m15 < ema50_m15

        trend_buy = ema9 > ema21 and hma_slope > 0 and trend_m15_up
        trend_sell = ema9 < ema21 and hma_slope < 0 and trend_m15_down

        # ── MEAN REVERSION (VWAP + RSI estremo) ──
        df_vwap = df.iloc[-min(78, len(df)):]
        tp = (df_vwap["high"] + df_vwap["low"] + df_vwap["close"]) / 3
        vol = df_vwap["tick_volume"]
        vwap = (tp * vol).sum() / vol.sum() if vol.sum() > 0 else df["close"].iloc[-1]
        rsi = compute_rsi(df, 14).iloc[-1]

        # ATR M5
        prev_close = df["close"].shift(1)
        tr = df.apply(lambda r: max(
            r["high"] - r["low"],
            abs(r["high"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
            abs(r["low"] - prev_close[r.name]) if pd.notna(prev_close[r.name]) else r["high"] - r["low"],
        ), axis=1)
        atr = tr.rolling(14).mean().iloc[-1]

        price = df["close"].iloc[-1]

        # MR: BUY se oversold (sotto VWAP - 1.5×ATR + RSI < 35), SELL se overbought
        mr_buy = price < (vwap - atr * 1.5) and rsi < 35
        mr_sell = price > (vwap + atr * 1.5) and rsi > 65

        # ── REVERSAL: disaccordo tra trend e MR ──
        # Reversal BUY: trend dice SELL (downtrend) MA MR dice BUY (oversold) → fade il downtrend
        reversal_buy = trend_sell and mr_buy
        # Reversal SELL: trend dice BUY (uptrend) MA MR dice SELL (overbought) → fade l'uptrend
        reversal_sell = trend_buy and mr_sell

        return Indicators(
            price=price,
            atr=atr,
            vwap=vwap,
            rsi=rsi,
            trend_buy=trend_buy,
            trend_sell=trend_sell,
            mr_buy=mr_buy,
            mr_sell=mr_sell,
            reversal_buy=reversal_buy,
            reversal_sell=reversal_sell,
        )

    def buy_condition(self, ind: Indicators) -> bool:
        return ind.reversal_buy

    def sell_condition(self, ind: Indicators) -> bool:
        return ind.reversal_sell

    def get_dynamic_sl_tp(self, ind: Indicators):
        atr = ind.atr
        if atr <= 0:
            return 100, 200
        # Reversal: SL stretto (1.5×ATR), TP moderato (2×ATR) — se non gira subito, esce
        sl = max(100, int(atr * 1.5 * 100))
        tp = max(sl + 50, int(atr * 2.0 * 100))
        sl = min(sl, 1500)
        tp = min(tp, 3000)
        return sl, tp

    def on_hold_action(self, ind, has_buy, has_sell, prev_signal):
        # Time exit: 30min — le reversal sono rapide o falliscono
        if (has_buy or has_sell) and getattr(ind, "position_age_seconds", 0) > 1800:
            return "close_buy" if has_buy else "close_sell"
        return None

    def get_log_details(self, ind: Indicators) -> str:
        parts = []
        if ind.trend_buy: parts.append("T↑")
        if ind.trend_sell: parts.append("T↓")
        if ind.mr_buy: parts.append("M↑")
        if ind.mr_sell: parts.append("M↓")
        parts.append(f"RSI:{ind.rsi:.1f}")
        parts.append(f"ATR:{ind.atr:.2f}")
        return f"(REV {' '.join(parts)})"

    def reverse_on_buy(self, has_sell: bool) -> bool:
        return False

    def reverse_on_sell(self, has_buy: bool) -> bool:
        return False


class MultiSymbolAI(SignalStrategy):
    """MULTI_AI — ragionamento intelligente su N simboli, fino a 3 posizioni in parallelo.

    Ogni ciclo raccoglie uno snapshot di mercato (ATR M5, regime M15, sessione,
    mercato aperto) per ogni simbolo del basket, lo invia a un LLM (OpenRouter)
    che decide per ciascuno BUY/SELL/HOLD con confidenza e SL/TP, e gestisce fino
    a `max_positions` posizioni contemporanee (con uscite automatiche).

    Senza OPENROUTER_API_KEY (o su errore LLM) usa un fallback deterministico:
    scoring multi-fattore (come SUPER_DM) per ogni simbolo, trade sul migliore.

    Config (strategy_params JSON):
      {"symbols": ["XAUUSD","EURUSD","GBPUSD"], "max_positions": 3,
       "model": "openrouter/free", "min_confidence": 0.6, "llm_interval": 300}
    """
    name = "MULTI_AI"
    requires_m1 = True
    requires_m5 = True
    requires_m15 = True

    DEFAULT_SYMBOLS = ["XAUUSD", "EURUSD", "GBPUSD"]
    DEFAULT_MAX_POSITIONS = 3
    DEFAULT_MIN_CONFIDENCE = 0.6
    DEFAULT_LLM_INTERVAL = 120  # secondi tra una chiamata LLM e l'altra

    def __init__(self):
        # Riuso di SUPER_DM per il fallback deterministico (scoring multi-fattore).
        self._dm = SuperXauDecisionStrategy()

    # ── config per-trader ──
    def _cfg(self, trader):
        params = getattr(trader, "strategy_params", None)
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except Exception:
                params = {}
        params = params or {}
        symbols = params.get("symbols") or [trader.selected_symbol] or self.DEFAULT_SYMBOLS
        if isinstance(symbols, str):
            symbols = [s.strip() for s in symbols.split(",") if s.strip()]
        symbols = [s for s in symbols if s] or self.DEFAULT_SYMBOLS
        return {
            "symbols": symbols,
            "max_positions": int(params.get("max_positions", self.DEFAULT_MAX_POSITIONS)),
            "model": params.get("model", "openrouter/free"),
            "min_confidence": float(params.get("min_confidence", self.DEFAULT_MIN_CONFIDENCE)),
            "llm_interval": int(params.get("llm_interval", self.DEFAULT_LLM_INTERVAL)),
        }

    @staticmethod
    def _sf(series, idx=-2, default=None):
        try:
            v = series.iloc[idx]
            if pd.isna(v):
                v = series.iloc[-1]
            if pd.isna(v):
                return default
            return float(v)
        except Exception:
            return default

    # ── snapshot mercato per simbolo ──
    def _snapshot(self, symbol, slave_url):
        try:
            with ThreadPoolExecutor(max_workers=3) as pool:
                f_m1 = pool.submit(get_data, symbol, 1, 100, slave_url)
                f_m5 = pool.submit(get_data, symbol, 5, 100, slave_url)
                f_m15 = pool.submit(get_data, symbol, 15, 300, slave_url)
                df_m1 = f_m1.result()
                df_m5 = f_m5.result()
                df_m15 = f_m15.result()
            if df_m5 is None or df_m5.empty:
                return {"symbol": symbol, "ok": False, "error": "Nessun dato M5"}
            atr_m5 = self._sf(compute_atr(df_m5))
            atr_m15_pct = None
            regime = "NORMAL"
            if df_m15 is not None and not df_m15.empty:
                atr_m15_pct = self._sf(compute_rolling_percentile(compute_atr(df_m15), REGIME_WINDOW))
                regime = compute_regime(atr_m15_pct, is_spike=False)
            return {
                "symbol": symbol,
                "ok": True,
                "atr_m5": round(atr_m5, 5) if atr_m5 is not None else None,
                "atr_m15_pct": round(atr_m15_pct, 3) if atr_m15_pct is not None else None,
                "regime": regime,
                "session": get_current_session(),
                "market_open": is_market_open(symbol),
                "night": is_night_time(),
                "_df": (df_m1, df_m5, df_m15),
            }
        except Exception as e:
            return {"symbol": symbol, "ok": False, "error": str(e)}

    # ── decisione ──
    def _decide(self, trader, cfg, snapshots, open_by_symbol):
        llm = self._llm_decide(trader, cfg, snapshots, open_by_symbol)
        if llm is not None:
            return llm
        return self._fallback_decide(cfg, snapshots)

    def _llm_decide(self, trader, cfg, snapshots, open_by_symbol):
        api_key = os.environ.get("OPENROUTER_API_KEY")
        if not api_key:
            return None
        prompt = self._build_prompt(cfg, snapshots, open_by_symbol)
        try:
            from openai import OpenAI
            client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=api_key, timeout=90)
            resp = client.chat.completions.create(
                model=cfg["model"],
                messages=[{"role": "user", "content": prompt}],
                max_tokens=2000,
            )
            content = resp.choices[0].message.content or ""
            data = _parse_llm_json(content)
            if not data or "decisions" not in data:
                return None
            return self._normalize_decisions(data["decisions"], cfg["symbols"])
        except Exception as e:
            log(trader.id, f"⚠️ MULTI_AI: errore LLM: {e}")
            return None

    def _normalize_decisions(self, raw, symbols):
        out = {}
        if not isinstance(raw, dict):
            return out
        for sym in symbols:
            d = raw.get(sym)
            if not isinstance(d, dict):
                continue
            action = str(d.get("action", "HOLD")).strip().upper()
            if action not in ("BUY", "SELL", "HOLD"):
                action = "HOLD"
            try:
                conf = float(d.get("confidence", 0.0))
            except Exception:
                conf = 0.0
            conf = max(0.0, min(1.0, conf))
            sl = d.get("sl_points")
            tp = d.get("tp_points")
            try:
                sl = int(sl) if sl is not None else None
            except Exception:
                sl = None
            try:
                tp = int(tp) if tp is not None else None
            except Exception:
                tp = None
            out[sym] = {
                "action": action,
                "confidence": conf,
                "sl_points": sl,
                "tp_points": tp,
                "reason": str(d.get("reason", ""))[:200],
            }
        return out

    def _fallback_decide(self, cfg, snapshots):
        """Deterministico: scoring multi-fattore (SUPER_DM) per simbolo, trade sul migliore."""
        scored = []
        for snap in snapshots:
            if not snap.get("ok"):
                continue
            df_m1, df_m5, df_m15 = snap.get("_df", (None, None, None))
            if df_m1 is None or df_m5 is None or df_m15 is None:
                continue
            try:
                ind = self._dm.compute_indicators(df_m1, df_m5, df_m15)
                sb, _ = self._dm._score_buy(ind)
                ss, _ = self._dm._score_sell(ind)
            except Exception:
                continue
            if sb >= ss and sb >= self._dm.THRESHOLD:
                scored.append((snap["symbol"], "BUY", sb, ind))
            elif ss > sb and ss >= self._dm.THRESHOLD:
                scored.append((snap["symbol"], "SELL", ss, ind))
        scored.sort(key=lambda x: x[2], reverse=True)
        out = {}
        for sym, action, score, ind in scored:
            sl, tp = self._dm.get_dynamic_sl_tp(ind)
            out[sym] = {
                "action": action,
                "confidence": round(score, 3),
                "sl_points": sl,
                "tp_points": tp,
                "reason": "fallback deterministico (no LLM)",
            }
        return out

    def _build_prompt(self, cfg, snapshots, open_by_symbol):
        lines = []
        for s in snapshots:
            if not s.get("ok"):
                lines.append(f"- {s['symbol']}: dati non disponibili")
                continue
            ob, os_ = open_by_symbol.get(s["symbol"], (False, False))
            pos = "BUY" if ob else ("SELL" if os_ else "nessuna")
            lines.append(
                f"- {s['symbol']}: regime={s['regime']} atr_m5={s['atr_m5']} "
                f"atr_m15_pct={s['atr_m15_pct']} sessione={s['session']} "
                f"aperto={s['market_open']} notte={s['night']} posizione_aperta={pos}"
            )
        block = "\n".join(lines) if lines else "Nessun simbolo."
        return f"""Sei un gestore di portafoglio per un sistema di trading automatico su MetaTrader 5.
Devi decidere, per OGNUNO dei simboli del basket, se aprire una posizione (BUY o SELL) o restare a guardare (HOLD).
Puoi avere al massimo {cfg['max_positions']} posizioni aperte contemporaneamente.

Momento attuale: {now_str()} (ora Roma).

## Stato di mercato del basket
{block}

## Regole
- Trade solo i setup più forti e puliti (regime TREND/NORMAL, ATR in espansione, non in spike/NEWS).
- In regime NEWS o RANGE debole, preferisci HOLD.
- Se un simbolo ha già una posizione aperta nella stessa direzione, resta HOLD (non raddoppiare).
- Assegna a ogni simbolo: action (BUY/SELL/HOLD), confidence (0-1), sl_points e tp_points (in punti, coerenti con l'ATR), reason breve in italiano.

## OUTPUT (SOLO JSON valido, niente testo fuori dal JSON)
{{"reasoning": "sintesi in italiano (max 120 parole)", "decisions": {{"<SIMBOLO>": {{"action": "BUY", "confidence": 0.8, "sl_points": 500, "tp_points": 600, "reason": "..."}}}}}}
Le chiavi di decisions devono essere esattamente i simboli del basket."""

    # ── ciclo live ──
    def run(self, trader_id: int):
        with sessions_lock:
            if trader_id not in sessions:
                return
            session = sessions[trader_id]
            trader = session["trader"]
            trader_data = session["trader_data"]

        cfg = self._cfg(trader)
        symbols = cfg["symbols"]
        slave_url = f"http://{trader_data['slave_ip']}:{trader_data['slave_port']}"
        log(trader_id, f"📋 {self.name}: basket={symbols} max_pos={cfg['max_positions']} conf>={cfg['min_confidence']}")

        # blocchi globali (notte / sessioni)
        if is_night_time() and getattr(trader, "block_night_trading", False):
            return
        sessions_filter = getattr(trader, "sessions_filter", None)
        if sessions_filter:
            allowed = [s.strip() for s in sessions_filter.split(",") if s.strip()]
            current = get_current_session()
            if allowed and current not in allowed:
                return

        # posizioni correnti sul basket
        try:
            resp = requests.get(f"{slave_url}/positions", timeout=5)
            if resp.status_code != 200:
                return
            positions = resp.json()
        except Exception:
            return

        open_by_symbol = {}
        for sym in symbols:
            ob = any(p["symbol"] == sym and p["type"] == 0 for p in positions)
            os_ = any(p["symbol"] == sym and p["type"] == 1 for p in positions)
            open_by_symbol[sym] = (ob, os_)
        open_count = sum(1 for ob, os_ in open_by_symbol.values() if ob or os_)

        # ── stato live per il dashboard (modalità + P&L posizione aperta) ──
        use_profit_tp = getattr(trader, 'use_profit_tp', False)
        profit_tp_value = getattr(trader, 'profit_tp_value', None)
        profit_tp_single = getattr(trader, 'profit_tp_single_trade', False)
        profit_mode = bool(use_profit_tp and profit_tp_value and profit_tp_value > 0)
        single_trade = profit_mode and profit_tp_single
        mode = "single_trade" if single_trade else ("profit_tp" if profit_mode else "normal")
        live_pos = None
        if open_count > 0:
            for p in positions:
                if p.get("symbol") in symbols:
                    live_pos = {
                        "symbol": p["symbol"],
                        "direction": "BUY" if p.get("type") == 0 else "SELL",
                        "profit": round(p.get("profit", 0), 2),
                    }
                    break
        with sessions_lock:
            if trader_id in sessions:
                sessions[trader_id]["_live"] = {
                    "mode": mode,
                    "profit_target": profit_tp_value if profit_mode else None,
                    "position": live_pos,
                    "open_count": open_count,
                }

        # decisione (LLM con cache, o fallback deterministico).
        # Gli snapshot (3 chiamate HTTP per simbolo) servono solo per la
        # decisione: si fetchano solo quando la cache scade, non a ogni ciclo.
        now_ts = time.time()
        cached = session.get("_multi_ai")
        if cached and now_ts - cached["ts"] < cfg["llm_interval"]:
            decisions = cached["decisions"]
        else:
            snapshots = [self._snapshot(sym, slave_url) for sym in symbols]
            decisions = self._decide(trader, cfg, snapshots, open_by_symbol)
            with sessions_lock:
                if trader_id in sessions:
                    sessions[trader_id]["_multi_ai"] = {"ts": now_ts, "decisions": decisions}

        # ── aggiorna _live con l'ultima decisione LLM ──
        with sessions_lock:
            if trader_id in sessions:
                live = sessions[trader_id].get("_live", {})
                # riassunto: primo simbolo con azione != HOLD, altrimenti HOLD
                llm_summary = None
                for sym in symbols:
                    d = decisions.get(sym)
                    if d and d.get("action") in ("BUY", "SELL"):
                        llm_summary = {
                            "symbol": sym,
                            "action": d["action"],
                            "confidence": d.get("confidence", 0),
                            "reason": d.get("reason", "")[:100],
                            "ts": now_ts,
                        }
                        break
                if llm_summary is None:
                    llm_summary = {"symbol": None, "action": "HOLD", "confidence": 0, "reason": "", "ts": now_ts}
                live["llm_last"] = llm_summary
                sessions[trader_id]["_live"] = live

        state_changed = False

        # ── Profit TP (close at profit): sovrascrive qualsiasi TP ──
        # DEBUG: log lo stato profit TP a ogni ciclo per diagnostica
        if open_count > 0:
            profits = [f"{p['symbol']}={p.get('profit',0):.2f}" for p in positions if p.get('symbol') in symbols]
            log(trader_id, f"🔍 ProfitTP: use={use_profit_tp} val={profit_tp_value} mode={profit_mode} single={single_trade} | pos: {', '.join(profits) or 'none'}")
        if profit_mode:
            for sym in symbols:
                ob, os_ = open_by_symbol.get(sym, (False, False))
                if not (ob or os_):
                    continue
                hit = next((p for p in positions if p["symbol"] == sym and p.get("profit", 0) >= profit_tp_value), None)
                if hit:
                    log(trader_id, f"💰 {self.name}: Profit TP {profit_tp_value}$ raggiunto per {sym} (profit: {hit['profit']:.2f})")
                    close_position_symbol(trader_id, sym)
                    open_by_symbol[sym] = (False, False)
                    open_count -= 1
                    state_changed = True

        # ── uscite: chiudi solo su segnale opposto (non su HOLD) ──
        # In single-trade non si esce da segnale: si attende solo il profit close.
        if not single_trade:
            for sym in symbols:
                ob, os_ = open_by_symbol.get(sym, (False, False))
                if not (ob or os_):
                    continue
                d = decisions.get(sym)
                want = d.get("action") if d else "HOLD"
                conf = d.get("confidence", 0.0) if d else 0.0
                if ob and want == "SELL" and conf >= cfg["min_confidence"]:
                    log(trader_id, f"🔻 {self.name}: chiudo BUY {sym} (flip SELL conf={conf:.2f})")
                    close_position_symbol(trader_id, sym)
                    open_by_symbol[sym] = (False, False)
                    open_count -= 1
                    state_changed = True
                elif os_ and want == "BUY" and conf >= cfg["min_confidence"]:
                    log(trader_id, f"🔻 {self.name}: chiudo SELL {sym} (flip BUY conf={conf:.2f})")
                    close_position_symbol(trader_id, sym)
                    open_by_symbol[sym] = (False, False)
                    open_count -= 1
                    state_changed = True

        # ── entrate: fino a max_positions (1 in single-trade) ──
        max_positions = 1 if single_trade else cfg["max_positions"]
        for sym in symbols:
            if open_count >= max_positions:
                break
            d = decisions.get(sym)
            if not d:
                continue
            action = d.get("action")
            conf = d.get("confidence", 0.0)
            if action not in ("BUY", "SELL") or conf < cfg["min_confidence"]:
                continue
            ob, os_ = open_by_symbol.get(sym, (False, False))
            if ob or os_:
                continue
            if not is_market_open(sym):
                continue
            direction = "buy" if action == "BUY" else "sell"
            sl = d.get("sl_points")
            tp = d.get("tp_points")
            if sl is None or tp is None:
                sl, tp = 500, 600
            # Con "close at profit" attivo il TP in $ gestito dal polling
            # sostituisce il TP hard: non lo imposto sull'ordine.
            if profit_mode:
                tp = None
                # Single trade: niente SL hard, chiude solo il profit close.
                if single_trade:
                    sl = None
            log(trader_id, f"🔥 {self.name}: {action} {sym} conf={conf:.2f} SL={sl} TP={tp} — {d.get('reason','')}")
            send_order_symbol(trader_id, sym, direction, sl_points=sl, tp_points=tp)
            open_by_symbol[sym] = (direction == "buy", direction == "sell")
            open_count += 1
            state_changed = True

        # Se lo stato è cambiato (apertura/chiusura), invalido la cache LLM:
        # il ciclo successivo ri-valuta subito con una decisione fresca, invece
        # di restare in idle fino allo scadere dell'intervallo.
        if state_changed:
            with sessions_lock:
                if trader_id in sessions:
                    sessions[trader_id].pop("_multi_ai", None)

    # ── compatibilità backtest (single-symbol, delega a SUPER_DM) ──
    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        return self._dm.compute_indicators(df_m1, df_m5, df_m15, df_h1)

    def buy_condition(self, ind):
        return self._dm.buy_condition(ind)

    def sell_condition(self, ind):
        return self._dm.sell_condition(ind)

    def get_dynamic_sl_tp(self, ind):
        return self._dm.get_dynamic_sl_tp(ind)

    def get_log_details(self, ind):
        return "(MULTI_AI)"


class MultiSymbolAISuper(MultiSymbolAI):
    """MULTI_AI_SUPER — estende MULTI_AI con snapshot ricco per il LLM.

    Aggiunge al prompt: EMA alignment (9/21/50), RSI M5+M15, MACD signal,
    posizione vs Bollinger, ADX, ultimi 8 prezzi M5.
    Tutto il resto (cache, uscite, sizing, fallback) ereditato da MULTI_AI.
    """
    name = "MULTI_AI_SUPER"

    def _snapshot(self, symbol, slave_url):
        snap = super()._snapshot(symbol, slave_url)
        if not snap.get("ok"):
            return snap
        df_m1, df_m5, df_m15 = snap.get("_df", (None, None, None))
        try:
            # EMA alignment M5
            ema9 = self._sf(compute_ema(df_m5, 9))
            ema21 = self._sf(compute_ema(df_m5, 21))
            ema50 = self._sf(compute_ema(df_m5, 50))
            price = self._sf(df_m5['close'])
            if ema9 and ema21 and ema50 and price:
                if price > ema9 > ema21 > ema50:
                    ema_align = "BULLISH"
                elif price < ema9 < ema21 < ema50:
                    ema_align = "BEARISH"
                else:
                    ema_align = "MIXED"
            else:
                ema_align = "N/A"

            # RSI
            rsi_m5 = self._sf(compute_rsi(df_m5, 14))
            rsi_m15 = self._sf(compute_rsi(df_m15, 14)) if df_m15 is not None else None

            # MACD M5
            macd_line, macd_sig = compute_macd(df_m5)
            macd_val = self._sf(macd_line)
            macd_sig_val = self._sf(macd_sig)
            macd_cross = "N/A"
            if macd_val is not None and macd_sig_val is not None:
                macd_cross = "BULL" if macd_val > macd_sig_val else "BEAR"

            # Bollinger M5
            bb_sma, bb_upper, bb_lower = compute_bollinger(df_m5)
            bb_pos = "N/A"
            if price is not None:
                bb_up = self._sf(bb_upper)
                bb_lo = self._sf(bb_lower)
                if bb_up is not None and bb_lo is not None:
                    if price > bb_up:
                        bb_pos = "ABOVE_UPPER"
                    elif price < bb_lo:
                        bb_pos = "BELOW_LOWER"
                    else:
                        bb_pos = "INSIDE"

            # ADX M15
            adx_val = None
            if df_m15 is not None:
                adx_df = compute_adx(df_m15)
                adx_val = self._sf(adx_df['ADX'])

            # Ultimi 8 prezzi M5
            recent_prices = df_m5['close'].tail(8).tolist()
            recent_prices = [round(p, 5) for p in recent_prices if pd.notna(p)]

            snap.update({
                "ema_align": ema_align,
                "rsi_m5": round(rsi_m5, 1) if rsi_m5 is not None else None,
                "rsi_m15": round(rsi_m15, 1) if rsi_m15 is not None else None,
                "macd": macd_cross,
                "bollinger": bb_pos,
                "adx_m15": round(adx_val, 1) if adx_val is not None else None,
                "recent_prices": recent_prices,
            })
        except Exception:
            pass
        return snap

    def _build_prompt(self, cfg, snapshots, open_by_symbol):
        lines = []
        for s in snapshots:
            if not s.get("ok"):
                lines.append(f"- {s['symbol']}: dati non disponibili")
                continue
            ob, os_ = open_by_symbol.get(s["symbol"], (False, False))
            pos = "BUY" if ob else ("SELL" if os_ else "nessuna")
            recent = s.get("recent_prices", [])
            recent_str = " → ".join(str(p) for p in recent) if recent else "N/A"
            lines.append(
                f"- {s['symbol']}:\n"
                f"  regime={s['regime']} atr_m5={s['atr_m5']} atr_m15_pct={s['atr_m15_pct']}\n"
                f"  EMA(9/21/50)={s.get('ema_align','N/A')} RSI_M5={s.get('rsi_m5','N/A')} RSI_M15={s.get('rsi_m15','N/A')}\n"
                f"  MACD={s.get('macd','N/A')} Bollinger={s.get('bollinger','N/A')} ADX_M15={s.get('adx_m15','N/A')}\n"
                f"  prezzi_ultimi_8_M5: {recent_str}\n"
                f"  sessione={s['session']} aperto={s['market_open']} notte={s['night']} posizione={pos}"
            )
        block = "\n".join(lines) if lines else "Nessun simbolo."
        return f"""Sei un gestore di portafoglio esperto per un sistema di trading automatico su MetaTrader 5.

Devi decidere, per OGNUNO dei simboli del basket, se aprire una posizione (BUY o SELL) o restare a guardare (HOLD).
Puoi avere al massimo {cfg['max_positions']} posizioni aperte contemporaneamente.

Momento attuale: {now_str()} (ora Roma).

## Stato di mercato del basket (dettagliato)
{block}

## Regole di trading
- Trade solo i setup con CONFLUENZA: almeno 3 indicatori allineati (es. EMA bullish + MACD bull + RSI non overbought + ADX > 20).
- In regime NEWS o RANGE debole (ADX < 15), preferisci HOLD.
- Se RSI_M5 > 75 (overbought) evita BUY; se RSI_M5 < 25 (oversold) evita SELL.
- Se il prezzo è ABOVE_UPPER Bollinger, il BUY ha rischio ridotto (estensione); se BELOW_LOWER, il SELL ha rischio ridotto.
- Se un simbolo ha già una posizione aperta nella stessa direzione, resta HOLD (non raddoppiare).
- Assegna a ogni simbolo: action (BUY/SELL/HOLD), confidence (0-1), sl_points e tp_points (in punti, coerenti con l'ATR), reason breve in italiano.

## OUTPUT (SOLO JSON valido, niente testo fuori dal JSON)
{{"reasoning": "sintesi in italiano (max 120 parole)", "decisions": {{"<SIMBOLO>": {{"action": "BUY", "confidence": 0.8, "sl_points": 500, "tp_points": 600, "reason": "..."}}}}}}
Le chiavi di decisions devono essere esattamente i simboli del basket."""


class SMCOrderBlockStrategy(SignalStrategy):
    """SMC — Order Block + Liquidity Sweep (M15).

    Logica:
    1. Rileva un liquidity sweep: il prezzo buca un swing low/high recente (wick)
       ma chiude oltre lo swing (rejection).
    2. Identifica l'Order Block: l'ultima candela contraria prima dell'impulso
       post-sweep.
    3. Entry quando il prezzo torna nella zona OB.
    4. SL oltre l'estremo dello sweep, TP a 2R.

    Filtro: ADX > 20 (serve direzione). Solo forex + gold.
    """

    name = "SMC_OB"
    requires_m1 = False
    requires_m5 = False
    requires_m15 = True
    requires_h1 = False

    SWING_LOOKBACK = 5
    SWEEP_LOOKBACK = 25
    OB_VALID_BARS = 20

    def compute_indicators(self, df_m1, df_m5, df_m15, df_h1=None):
        df = df_m15
        close = df['close'].values
        high = df['high'].values
        low = df['low'].values
        open_ = df['open'].values
        n = len(close)

        atr_val = self._calc_atr(high, low, close, 14)
        adx_val = self._calc_adx(high, low, close, 14)

        swing_lows = []
        swing_highs = []
        lb = self.SWING_LOOKBACK
        for i in range(lb, n - lb):
            if low[i] == min(low[i - lb:i + lb + 1]):
                swing_lows.append((i, low[i]))
            if high[i] == max(high[i - lb:i + lb + 1]):
                swing_highs.append((i, high[i]))

        sweep_info = None
        start_search = max(lb, n - self.SWEEP_LOOKBACK)
        for i in range(start_search, n):
            for si, sl_price in swing_lows:
                if si < i - lb and low[i] < sl_price and close[i] > sl_price:
                    sweep_info = {'type': 'sweep_low', 'sweep_idx': i, 'sweep_price': float(sl_price), 'sweep_extreme': float(low[i])}
                    break
            if sweep_info:
                break
            for si, sh_price in swing_highs:
                if si < i - lb and high[i] > sh_price and close[i] < sh_price:
                    sweep_info = {'type': 'sweep_high', 'sweep_idx': i, 'sweep_price': float(sh_price), 'sweep_extreme': float(high[i])}
                    break
            if sweep_info:
                break

        ob_zone = None
        if sweep_info:
            sweep_idx = sweep_info['sweep_idx']
            if sweep_info['type'] == 'sweep_low':
                for j in range(sweep_idx, max(sweep_idx - 6, 0), -1):
                    if close[j] < open_[j]:
                        ob_zone = {'type': 'buy_ob', 'top': float(high[j]), 'bottom': float(low[j]), 'idx': j}
                        break
            else:
                for j in range(sweep_idx, max(sweep_idx - 6, 0), -1):
                    if close[j] > open_[j]:
                        ob_zone = {'type': 'sell_ob', 'top': float(high[j]), 'bottom': float(low[j]), 'idx': j}
                        break

        current_price = float(close[-1])
        in_ob = False
        ob_fresh = False
        if ob_zone:
            in_ob = ob_zone['bottom'] <= current_price <= ob_zone['top']
            ob_fresh = (n - 1 - ob_zone['idx']) <= self.OB_VALID_BARS

        ind = Indicators()
        ind.atr_m5_val = atr_val
        ind.atr_m5 = atr_val
        ind._smc_adx = adx_val
        ind._smc_sweep = sweep_info
        ind._smc_ob = ob_zone
        ind._smc_in_ob = in_ob and ob_fresh
        ind._smc_close = current_price
        return ind

    def buy_condition(self, ind):
        if not getattr(ind, '_smc_in_ob', False) or getattr(ind, '_smc_adx', 0) < 20:
            return False
        ob = getattr(ind, '_smc_ob', None)
        return ob is not None and ob['type'] == 'buy_ob'

    def sell_condition(self, ind):
        if not getattr(ind, '_smc_in_ob', False) or getattr(ind, '_smc_adx', 0) < 20:
            return False
        ob = getattr(ind, '_smc_ob', None)
        return ob is not None and ob['type'] == 'sell_ob'

    def get_dynamic_sl_tp(self, ind):
        atr = getattr(ind, 'atr_m5_val', 10) or 10
        sweep = getattr(ind, '_smc_sweep', None)
        close = getattr(ind, '_smc_close', 0)
        ob = getattr(ind, '_smc_ob', None)
        # Usa la distanza dal bordo OB più lontano come SL base
        if ob:
            if ob['type'] == 'buy_ob':
                sl_dist = close - ob['bottom']
            else:
                sl_dist = ob['top'] - close
        elif sweep:
            sl_dist = abs(close - sweep['sweep_extreme'])
        else:
            sl_dist = atr * 1.5
        sl_dist = max(sl_dist, atr * 1.0)
        sl_points = max(int(sl_dist / 0.01), 200)
        tp_points = int(sl_points * 2)
        return sl_points, tp_points

    def get_log_details(self, ind):
        parts = []
        s = getattr(ind, '_smc_sweep', None)
        if s:
            d = 'LOW' if s['type'] == 'sweep_low' else 'HIGH'
            parts.append(f"sweep {d} @{s['sweep_price']:.2f} ext={s['sweep_extreme']:.2f}")
        ob = getattr(ind, '_smc_ob', None)
        if ob:
            parts.append(f"OB [{ob['bottom']:.2f}-{ob['top']:.2f}]")
        parts.append(f"ADX={getattr(ind, '_smc_adx', 0):.1f} ATR={getattr(ind, 'atr_m5_val', 0):.2f} inOB={getattr(ind, '_smc_in_ob', False)}")
        return " | ".join(parts)

    @staticmethod
    def _calc_atr(high, low, close, period=14):
        n = len(close)
        if n < period + 1:
            return 0.0
        trs = [max(high[i] - low[i], abs(high[i] - close[i-1]), abs(low[i] - close[i-1])) for i in range(1, n)]
        atr = sum(trs[:period]) / period
        for tr in trs[period:]:
            atr = (atr * (period - 1) + tr) / period
        return atr

    @staticmethod
    def _calc_adx(high, low, close, period=14):
        n = len(close)
        if n < period * 2:
            return 0.0
        plus_dm = [0.0] * n
        minus_dm = [0.0] * n
        tr = [0.0] * n
        for i in range(1, n):
            up = high[i] - high[i-1]
            down = low[i-1] - low[i]
            plus_dm[i] = up if (up > down and up > 0) else 0.0
            minus_dm[i] = down if (down > up and down > 0) else 0.0
            tr[i] = max(high[i] - low[i], abs(high[i] - close[i-1]), abs(low[i] - close[i-1]))
        atr_s = sum(tr[1:period+1])
        pdm_s = sum(plus_dm[1:period+1])
        mdm_s = sum(minus_dm[1:period+1])
        dx_values = []
        for i in range(period + 1, n):
            atr_s = atr_s - atr_s / period + tr[i]
            pdm_s = pdm_s - pdm_s / period + plus_dm[i]
            mdm_s = mdm_s - mdm_s / period + minus_dm[i]
            if atr_s == 0:
                dx_values.append(0.0)
                continue
            pdi = 100 * pdm_s / atr_s
            mdi = 100 * mdm_s / atr_s
            dx_values.append(100 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) > 0 else 0.0)
        if len(dx_values) < period:
            return 0.0
        adx = sum(dx_values[:period]) / period
        for dx in dx_values[period:]:
            adx = (adx * (period - 1) + dx) / period
        return adx


STRATEGIES = {
    "BASE_NOHOLD": NoReverseStrategy(),
    "EURUSD_NOHOLD": EurUsdStrategy(),
    "SUPER": SuperXauNoCloseStrategy(),
    "SUPER_ADAPTIVE": SuperXauAdaptiveStrategy(),
    "SUPER_DM": SuperXauDecisionStrategy(),
    "SUPER_PRO": SuperXauProStrategy(),
    "SUPER_LIVE": SuperXauLiveStrategy(),
    "SMC_OB": SMCOrderBlockStrategy(),
    "ICHIMOKU": IchimokuXauStrategy(),
    "MSFT": MsftStrategy(),
    "MSFT_PRO": MsftProStrategy(),
    "MSFT_SCALP": MsftScalpStrategy(),
    "NVDA": NvdaStrategy(),
    "SUPER_USDJPY": SuperUsdJpyStrategy(),
    "GBPUSD": GbpUsdStrategy(),
    "GBPJPY": GbpJpyStrategy(),
    "AUDJPY": AudJpyStrategy(),
    "SCALPER_M1": ScalperM1Strategy(),
    "LONDON_BREAKOUT": LondonBreakoutStrategy(),
    "SESSION_BREAK": SessionBreakStrategy(),
    "AUTO": AutoStrategy(),
    "AUTO_VOTE": AutoVoteStrategy(),
    "AUTO_REVERSAL": AutoReversalStrategy(),
    "MULTI_AI": MultiSymbolAI(),
    "MULTI_AI_SUPER": MultiSymbolAISuper(),
}

DEFAULT_STRATEGY = NoReverseStrategy(close_on_hold=True)


# ─────────────────────── POLLING LOOP ───────────────────────

def run_signal_logic(trader_id: int):
    with sessions_lock:
        if trader_id not in sessions:
            return
        trader = sessions[trader_id]["trader"]

    chosen = trader.selected_signal or "BASE"
    if chosen == "SUPER_ADAPTIVE":
        # Istanza per-trader: i parametri JSON non devono essere condivisi
        # tra trader diversi (STRATEGIES contiene singleton).
        strategy = SuperXauAdaptiveStrategy(getattr(trader, "strategy_params", None))
    else:
        strategy = STRATEGIES.get(chosen, DEFAULT_STRATEGY)
    strategy.run(trader_id)


def polling_loop_timer(trader_id: int):
    with sessions_lock:
        if trader_id not in sessions:
            return
        session = sessions[trader_id]
        trader = session["trader"]

    try:
        run_signal_logic(trader_id)
    except Exception as e:
        # Non far morire il loop: un'eccezione non gestita impediva la
        # riprogrammazione del timer e il trader restava muto per sempre.
        log(trader_id, f"❌ Errore nel ciclo di polling: {e!r}")

    interval = int(trader.custom_signal_interval or 5)
    with sessions_lock:
        if trader_id in sessions:
            t = threading.Timer(interval, polling_loop_timer, args=[trader_id])
            sessions[trader_id]["timer"] = t
            t.start()


# ─────────────────────── API ENDPOINTS ───────────────────────

class StopPollingRequest(BaseModel):
    trader_id: int


@router.post("/start_polling")
def start_polling(trader: Trader):
    tid = trader.id
    conn = get_connection()
    cursor = conn.cursor(dictionary=True)
    try:
        trader_data = get_trader(cursor, tid)
        if not trader_data:
            return {"status": "error", "message": "Trader non trovato"}

        with sessions_lock:
            if tid in sessions and sessions[tid].get("timer"):
                sessions[tid]["timer"].cancel()

            sessions[tid] = {
                "trader": trader,
                "trader_data": trader_data,
                "prev_signal": "HOLD",
                "timer": None,
                "logs": [],
                "first_cycle": True,
            }
    finally:
        cursor.close()
        conn.close()

    # SUPER_ADAPTIVE: l'agente adaptive viene avviato automaticamente
    # (gli altri segnali restano invariati, eventuale toggle manuale preservato).
    if trader.selected_signal == "SUPER_ADAPTIVE" and not adaptive_routes.get_agent(tid):
        adaptive_routes.start_adaptive(adaptive_routes.AdaptiveStartRequest(
            trader_id=tid,
            strategy_name="SUPER_ADAPTIVE",
            symbol=trader.selected_symbol or "XAUUSD",
        ))

    global_log(f"▶ START {trader.name} | {trader.selected_symbol}")
    polling_loop_timer(tid)
    return {"status": "started", "trader_id": tid}


@router.get("/polling_status")
def polling_status():
    """Restituisce gli id dei trader con polling attivo + stato live."""
    with sessions_lock:
        listening = list(sessions.keys())
        live = {}
        for tid in listening:
            s = sessions[tid]
            live[tid] = s.get("_live", {})
    return {"listening": listening, "live": live}


@router.post("/stop_polling")
def stop_polling(req: StopPollingRequest):
    trader_id = req.trader_id
    with sessions_lock:
        if trader_id in sessions:
            trader = sessions[trader_id].get("trader")
            timer = sessions[trader_id].get("timer")
            if timer:
                timer.cancel()
            trader_name = trader.name if trader else str(trader_id)
            trader_symbol = trader.selected_symbol if trader else "?"
            agent = adaptive_routes.get_agent(trader_id)
            if agent and getattr(agent, "strategy_name", None) == "SUPER_ADAPTIVE":
                adaptive_routes.stop_adaptive(adaptive_routes.AdaptiveStopRequest(trader_id=trader_id))
            del sessions[trader_id]
            global_log(f"⏹ STOP {trader_name} | {trader_symbol}")
            return {"status": "stopped", "trader_id": trader_id}
    return {"status": "not_running"}


@router.get("/logs")
def get_logs(trader: str = None, limit: int = 200):
    """Restituisce i log di polling, opz. filtrati per nome trader."""
    lines = logs
    if trader:
        lines = [l for l in lines if trader in l]
    return {"logs": lines[-limit:]}


@router.post("/logs/clear")
def clear_logs(trader: str = None):
    """Svuota i log, opz. solo quelli del trader indicato."""
    if trader:
        to_remove = [l for l in logs if trader in l]
        for l in to_remove:
            logs.remove(l)
    else:
        logs.clear()
    return {"status": "ok", "remaining": len(logs)}
