import os
import time
import pyotp
import requests
from collections import deque
from datetime import datetime, time as dtime, timedelta
import pytz

# --- CONFIGURATION & SECRETS ---
API_KEY = os.environ.get("API_KEY", "").strip()
TOTP_SECRET = os.environ.get("TOTP_SECRET", "").strip()
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_ID = "998531939"  # Strict personal chat ID

IST = pytz.timezone("Asia/Kolkata")
GROWW_BASE = "https://api.groww.in/v1"

# --- SPEED & RISK SETTINGS ---
POLL_INTERVAL_SEC = 5       # Fast 5-second live scan
REGIME_WINDOW_SEC = 1200    # 20-minute rolling window for Range & Trend Efficiency
REGIME_COOLDOWN_SEC = 60    # Prevent instant back-to-back regime flips
SPOT_SL_TWO_WAY = 105.0     # Spot SL for TWO-WAY swing
SPOT_SL_ONE_WAY = 115.0     # Spot SL for ONE-WAY trend

LOT_SIZE = 20               # BSE SENSEX 1 lot = 20 qty
DEFAULT_LOTS = 5            # 5 lots = 100 qty
MAX_DAILY_LOSS = 6000       # Hard daily loss cap (-₹6,000)
MAX_RISK_PER_TRADE = 2500   # Max risk per trade (₹2,500 = 25 opt pts on 5 lots)

# --- PERSISTENT HTTP SESSIONS (Keep-Alive for lower latency) ---
groww_session = requests.Session()
tg_session = requests.Session()

# --- STATE TRACKING ---
price_history = deque()  # Stores (timestamp, spot_price) for last 20 mins
current_regime = None
last_regime_ts = 0
signal_counter = 0
active_trade = None
last_exit_ts = 0


def now_ist():
    return datetime.now(IST)


def send_telegram(text: str):
    if not TELEGRAM_TOKEN:
        print("Missing TELEGRAM_TOKEN")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {
        "chat_id": CHAT_ID,
        "text": text,
        "disable_web_page_preview": True,
    }
    try:
        r = tg_session.post(url, json=payload, timeout=5)
        if r.status_code != 200:
            print(f"Telegram error {r.status_code}: {r.text}")
    except Exception as e:
        print(f"Telegram exception: {e}")


def get_groww_access_token() -> str:
    totp = pyotp.TOTP(TOTP_SECRET).now()
    url = f"{GROWW_BASE}/token/api/access"
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json",
    }
    resp = groww_session.post(url, headers=headers, json={"key_type": "totp", "totp": totp}, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    token = data.get("token") or data.get("access_token") or data.get("data", {}).get("token")
    if not token:
        raise RuntimeError(f"Unexpected token response: {data}")
    return token


def get_sensex_spot() -> float:
    url = f"{GROWW_BASE}/live-data/quote"
    params = {"exchange": "BSE", "segment": "CASH", "trading_symbol": "SENSEX"}
    resp = groww_session.get(url, params=params, timeout=5)
    resp.raise_for_status()
    payload = resp.json().get("payload", resp.json())
    return float(payload.get("last_price", 0))


def get_nearest_expiry() -> str:
    """Fetches nearest active BSE SENSEX F&O expiry with automatic fallback."""
    today = now_ist().date()
    today_str = today.strftime("%Y-%m-%d")
    try:
        url = f"{GROWW_BASE}/historical/contracts"
        params = {
            "exchange": "BSE",
            "segment": "FNO",
            "underlying_symbol": "SENSEX",
            "expiry_month": today.strftime("%Y-%m"),
        }
        resp = groww_session.get(url, params=params, timeout=8)
        if resp.status_code == 200:
            data = resp.json().get("payload", resp.json())
            expiries = sorted(data.get("expiries", []))
            valid = [e for e in expiries if e >= today_str]
            if valid:
                return valid[0]
    except Exception as e:
        print(f"Expiry warning: {e}")

    # Safe Fallback: Nearest Thursday weekly expiry
    days_ahead = (3 - today.weekday()) % 7
    return (today + timedelta(days=days_ahead)).strftime("%Y-%m-%d")


def get_oi_summary(expiry: str, spot: float):
    """Returns (pcr, bias, resistance, support) from live Groww option chain."""
    try:
        url = f"{GROWW_BASE}/option-chain/exchange/BSE/underlying/SENSEX"
        resp = groww_session.get(url, params={"expiry_date": expiry}, timeout=5)
        if resp.status_code != 200:
            base = round(spot / 1000) * 1000
            return 1.0, "NEUTRAL", base + 1000, base - 1000

        chain = resp.json().get("payload", resp.json())
        strikes_map = chain.get("strikes", {})
        total_ce_oi, total_pe_oi = 0, 0
        max_ce_oi, max_pe_oi = -1, -1
        res_strike, sup_strike = spot + 500, spot - 500

        for k, v in strikes_map.items():
            s = float(k)
            ce_oi = int((v.get("CE") or {}).get("open_interest", 0))
            pe_oi = int((v.get("PE") or {}).get("open_interest", 0))
            total_ce_oi += ce_oi
            total_pe_oi += pe_oi
            if ce_oi > max_ce_oi:
                max_ce_oi, res_strike = ce_oi, s
            if pe_oi > max_pe_oi:
                max_pe_oi, sup_strike = pe_oi, s

        pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0
        bias = "BULLISH" if pcr >= 1.1 else ("BEARISH" if pcr <= 0.85 else "NEUTRAL")
        return pcr, bias, res_strike, sup_strike
    except Exception:
        base = round(spot / 1000) * 1000
        return 1.0, "NEUTRAL", base + 1000, base - 1000


def compute_regime(now_ts: float, ltp: float):
    """Calculates 20-minute Range & Trend Efficiency to classify CHOP / TWO_WAY / ONE_WAY."""
    price_history.append((now_ts, ltp))
    while price_history and (now_ts - price_history[0][0]) > REGIME_WINDOW_SEC:
        price_history.popleft()

    if len(price_history) < 6:
        return "CHOP", 0.0, 0.0, ltp, ltp

    prices = [p for _, p in price_history]
    r_high = max(prices)
    r_low = min(prices)
    r_range = r_high - r_low

    net_move = abs(prices[-1] - prices[0])
    total_path = sum(abs(prices[i] - prices[i - 1]) for i in range(1, len(prices)))
    efficiency = round(net_move / total_path, 2) if total_path > 0 else 0.0

    if r_range < 100:
        regime = "CHOP"
    elif efficiency >= 0.45:
        regime = "ONE_WAY"
    else:
        regime = "TWO_WAY"

    return regime, r_range, efficiency, r_high, r_low


def format_regime_msg(regime: str, r_range: float, efficiency: float) -> str:
    if regime == "CHOP":
        action = "Paused (Avoiding Chop)"
    elif regime == "ONE_WAY":
        action = "Uncapped Trend Waves"
    else:
        action = "Range-Edge Reversals"

    return (
        f"MARKET REGIME: {regime}\n"
        f"20m Range: {int(round(r_range))} pts | Trend Efficiency: {efficiency:.2f}\n"
        f"Action: {action}"
    )


def run_bot():
    global current_regime, last_regime_ts, signal_counter, active_trade, last_exit_ts

    token = get_groww_access_token()
    groww_session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })

    expiry = get_nearest_expiry()
    spot_init = get_sensex_spot()
    pcr, bias, res_lvl, sup_lvl = get_oi_summary(expiry, spot_init)

    send_telegram(
        f"SENSEX ADAPTIVE BOT ACTIVE ({now_ist().strftime('%Y-%m-%d')})\n"
        f"Expiry: {expiry} | LTP: {spot_init:.2f}\n"
        f"OI Bias: {bias} (PCR: {pcr})\n"
        f"Resistance: {res_lvl:.1f} | Support: {sup_lvl:.1f}\n"
        f"Regimes: ONE-WAY (Uncapped Trail) | TWO-WAY (Swing Book) | CHOP (Auto-Pause)"
    )

    market_close = dtime(15, 25)
    market_open = dtime(9, 15)

    while True:
        current_dt = now_ist()
        if current_dt.time() >= market_close:
            send_telegram(
                f"🏁 SESSION CLOSED (3:25 PM IST)\nTotal Signals: {signal_counter}"
            )
            break

        if current_dt.time() < market_open:
            time.sleep(5)
            continue

        loop_start = time.time()
        try:
            ltp = get_sensex_spot()
            if ltp <= 0:
                time.sleep(POLL_INTERVAL_SEC)
                continue

            regime, r_range, efficiency, r_high, r_low = compute_regime(loop_start, ltp)

            # 1. Send Market Regime updates with 60s cooldown (prevents rapid flips)
            if regime != current_regime and r_range > 0 and (loop_start - last_regime_ts) >= REGIME_COOLDOWN_SEC:
                current_regime = regime
                last_regime_ts = loop_start
                send_telegram(format_regime_msg(regime, r_range, efficiency))

            # 2. Manage Active Trade (Single RISK-FREE alert / Profit Locked / SL Hit / Target)
            if active_trade is not None:
                side = active_trade["side"]
                strike = active_trade["strike"]
                entry = active_trade["entry"]
                sl = active_trade["sl"]
                sl_pts = active_trade["sl_pts"]
                target = active_trade["target"]

                profit_pts = (ltp - entry) if side == "CE" else (entry - ltp)

                # Lock +20 pts once trade moves +75 pts in favor (fires ONCE only)
                if not active_trade["risk_free"] and profit_pts >= 75:
                    new_sl = round(entry + 20, 1) if side == "CE" else round(entry - 20, 1)
                    active_trade["sl"] = new_sl
                    active_trade["risk_free"] = True
                    send_telegram(
                        f"RISK-FREE ({strike} {side}): +{int(round(profit_pts))} pts | SL -> {new_sl:.1f}"
                    )

                # Check Exit: Target Hit
                elif active_trade["mode"] == "TWO_WAY" and (
                    (side == "CE" and ltp >= target) or (side == "PE" and ltp <= target)
                ):
                    send_telegram(
                        f"TWO-WAY TARGET HIT (+{int(round(profit_pts))} pts) ({strike} {side}): Exit @ {ltp:.2f}"
                    )
                    active_trade = None
                    last_exit_ts = loop_start

                # Check Exit: Stop Loss / Profit Locked Hit
                elif (side == "CE" and ltp <= sl) or (side == "PE" and ltp >= sl):
                    if active_trade["risk_free"]:
                        send_telegram(
                            f"PROFIT LOCKED (+20 pts) ({strike} {side}): Exit @ {ltp:.2f}"
                        )
                    else:
                        send_telegram(
                            f"SL HIT (-{int(sl_pts)} pts) ({strike} {side}): Exit @ {ltp:.2f}"
                        )
                    active_trade = None
                    last_exit_ts = loop_start

            # 3. Look for New Signal when flat (no active trade) and outside CHOP
            elif regime != "CHOP" and (loop_start - last_exit_ts) >= 90 and len(price_history) >= 12:
                signal_side = None
                mode = regime
                reason = ""
                target_pts = 110.0
                sl_pts = SPOT_SL_TWO_WAY if regime == "TWO_WAY" else SPOT_SL_ONE_WAY

                if regime == "TWO_WAY":
                    if ltp >= (r_high - 25) and ltp < r_high:
                        signal_side = "PE"
                        reason = "Top Rejection Fade"
                        target_pts = round(max(110.0, r_range * 0.85), 1)
                    elif ltp <= (r_low + 25) and ltp > r_low:
                        signal_side = "CE"
                        reason = "Bottom Edge Bounce"
                        target_pts = round(max(110.0, r_range * 0.85), 1)

                elif regime == "ONE_WAY":
                    if ltp >= (r_high - 10):
                        signal_side = "CE"
                        target_pts = 130.0
                    elif ltp <= (r_low + 10):
                        signal_side = "PE"
                        target_pts = 130.0

                if signal_side:
                    signal_counter += 1
                    atm_strike = int(round(ltp / 100) * 100)

                    if signal_side == "CE":
                        target_price = round(ltp + target_pts, 1)
                        sl_price = round(ltp - sl_pts, 1)
                        t_label = f"+{int(target_pts)} pts"
                        sl_label = f"-{int(sl_pts)} pts"
                    else:
                        target_price = round(ltp - target_pts, 1)
                        sl_price = round(ltp + sl_pts, 1)
                        t_label = f"-{int(target_pts)} pts"
                        sl_label = f"+{int(sl_pts)} pts"

                    active_trade = {
                        "side": signal_side,
                        "strike": atm_strike,
                        "entry": ltp,
                        "target": target_price,
                        "sl": sl_price,
                        "sl_pts": sl_pts,
                        "mode": mode,
                        "risk_free": False,
                    }

                    if mode == "ONE_WAY":
                        pcr_live, bias_live, _, _ = get_oi_summary(expiry, ltp)
                        send_telegram(
                            f"SIGNAL #{signal_counter} [ONE-WAY TREND]: BUY {atm_strike} {signal_side} @ {ltp:.2f}\n"
                            f"Target: Uncapped Trail (T1 @ {target_price:.1f})\n"
                            f"Stop Loss: {sl_price:.1f} ({sl_label}) | {bias_live} (PCR: {pcr_live})"
                        )
                    else:
                        send_telegram(
                            f"SIGNAL #{signal_counter} [TWO-WAY SWING]: BUY {atm_strike} {signal_side} @ {ltp:.2f}\n"
                            f"{reason} -> Book Target: {target_price:.1f} ({t_label})\n"
                            f"Stop Loss: {sl_price:.1f} ({sl_label})"
                        )

        except Exception as loop_err:
            print(f"Loop error: {loop_err}")

        elapsed = time.time() - loop_start
        time.sleep(max(0.5, POLL_INTERVAL_SEC - elapsed))


if __name__ == "__main__":
    run_bot()
