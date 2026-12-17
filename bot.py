import os
import time
import pyotp
import requests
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
ALERT_COOLDOWN_SEC = 120    # 2-minute cooldown per wave
MIN_RETRIGGER_PTS = 80      # Re-alert same side after 80-pt move

LOT_SIZE = 20               # BSE SENSEX 1 lot = 20 qty
DEFAULT_LOTS = 5            # 5 lots = 100 qty
MAX_DAILY_LOSS = 6000       # Hard daily loss cap (-₹6,000)
MAX_RISK_PER_TRADE = 2500   # Max risk per trade (₹2,500 = 25 pts on 5 lots)

# --- PERSISTENT HTTP SESSIONS (Keep-Alive for lower latency) ---
groww_session = requests.Session()
tg_session = requests.Session()

SESSION_STATE = {
    "date": None,
    "open_price": None,
    "regime": "SCANNING",
    "alert_count": 0,
    "last_alert_ts": 0,
    "last_signal_side": None,
    "last_trigger_level": None,
}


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
        "parse_mode": "HTML",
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


def get_sensex_spot() -> dict:
    url = f"{GROWW_BASE}/live-data/quote"
    params = {"exchange": "BSE", "segment": "CASH", "trading_symbol": "SENSEX"}
    resp = groww_session.get(url, params=params, timeout=5)
    resp.raise_for_status()
    payload = resp.json().get("payload", resp.json())
    ohlc = payload.get("ohlc", {})
    return {
        "ltp": float(payload.get("last_price", 0)),
        "open": float(ohlc.get("open", 0)),
        "high": float(ohlc.get("high", 0)),
        "low": float(ohlc.get("low", 0)),
        "close": float(ohlc.get("close", 0)),
    }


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
        print(f"Expiry API warning: {e}")

    # Safe Fallback: Nearest Thursday weekly expiry
    days_ahead = (3 - today.weekday()) % 7
    return (today + timedelta(days=days_ahead)).strftime("%Y-%m-%d")


def get_filtered_option(expiry: str, spot: float, opt_type: str) -> dict | None:
    url = f"{GROWW_BASE}/option-chain/exchange/BSE/underlying/SENSEX"
    resp = groww_session.get(url, params={"expiry_date": expiry}, timeout=5)
    resp.raise_for_status()
    chain = resp.json().get("payload", resp.json())
    strikes_map = chain.get("strikes", {})

    atm_strike = round(spot / 100) * 100
    candidate_strikes = (
        [atm_strike, atm_strike - 100] if opt_type == "CE" else [atm_strike, atm_strike + 100]
    )

    for strike in candidate_strikes:
        strike_data = strikes_map.get(str(strike)) or strikes_map.get(str(float(strike)))
        if not strike_data:
            continue
        leg = strike_data.get(opt_type)
        if not leg:
            continue

        ltp = float(leg.get("ltp", 0))
        oi = int(leg.get("open_interest", 0))
        vol = int(leg.get("volume", 0))
        bid = float(leg.get("bid_price", ltp))
        ask = float(leg.get("ask_price", ltp))
        spread = round(abs(ask - bid), 2)

        if ltp >= 30.0 and oi >= 50000 and vol >= 10000 and spread <= 5.0:
            return {
                "strike": int(strike),
                "type": opt_type,
                "expiry": expiry,
                "ltp": round(ltp, 2),
                "spread": spread,
            }
    return None


def classify_regime(spot_data: dict) -> str:
    ltp = spot_data["ltp"]
    day_open = spot_data["open"] or ltp
    day_high = spot_data["high"] or ltp
    day_low = spot_data["low"] or ltp
    intraday_range = day_high - day_low

    if intraday_range < 140:
        return "CHOP"

    pos_in_range = (ltp - day_low) / max(intraday_range, 1)
    if (pos_in_range >= 0.78 and ltp > day_open + 100) or (
        pos_in_range <= 0.22 and ltp < day_open - 100
    ):
        return "ONE_WAY"

    return "TWO_WAY"


def format_risk_alert(side: str, regime: str, spot: float, level: float, contract: dict) -> str:
    qty = DEFAULT_LOTS * LOT_SIZE  # 100 qty
    entry_prem = contract["ltp"]
    sl_points = round(MAX_RISK_PER_TRADE / qty, 1)  # 25.0 pts
    sl_prem = max(1.0, round(entry_prem - sl_points, 1))
    t1_prem = round(entry_prem + (sl_points * 1.5), 1)
    t2_prem = round(entry_prem + (sl_points * 2.5), 1)

    icon = "🟢" if side == "CE" else "🔴"
    return (
        f"{icon} <b>FAST {side} TRIGGER ({regime})</b>\n"
        f"• <b>Spot:</b> {spot:,.2f} (Trigger: {level:,.0f})\n"
        f"• <b>Strike:</b> <code>{contract['strike']} {side}</code> | <b>Prem:</b> ₹{entry_prem:.2f} (Spr: ₹{contract['spread']:.1f})\n"
        f"• <b>System SL:</b> <b>₹{sl_prem:.1f}</b> (-₹{MAX_RISK_PER_TRADE:,})\n"
        f"• <b>T1 (50%):</b> ₹{t1_prem:.1f} (+₹3,750) | <b>T2:</b> ₹{t2_prem:.1f}+ (+₹6,250+)\n"
        f"<i>Place SL ₹{sl_prem:.1f} immediately. Daily Cap: -₹{MAX_DAILY_LOSS:,}.</i>"
    )


def run_bot():
    token = get_groww_access_token()
    groww_session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })

    expiry = get_nearest_expiry()
    spot_init = get_sensex_spot()
    SESSION_STATE["date"] = now_ist().strftime("%Y-%m-%d")
    SESSION_STATE["open_price"] = spot_init["open"] or spot_init["ltp"]

    send_telegram(
        f"⚡ <b>SENSEX FAST BOT ACTIVE (5s Scan)</b>\n"
        f"• <b>Expiry:</b> {expiry} | <b>Spot:</b> {spot_init['ltp']:,.2f}\n"
        f"• <b>Daily Cap:</b> -₹{MAX_DAILY_LOSS:,} | <b>SL:</b> -₹{MAX_RISK_PER_TRADE:,} (-25 pts)"
    )

    market_close = dtime(15, 25)
    market_open = dtime(9, 15)

    while True:
        current_dt = now_ist()
        if current_dt.time() >= market_close:
            send_telegram(
                f"🏁 <b>SESSION CLOSED</b> | Alerts: {SESSION_STATE['alert_count']} | Regime: {SESSION_STATE['regime']}"
            )
            break

        if current_dt.time() < market_open:
            time.sleep(5)
            continue

        loop_start = time.time()
        try:
            spot_data = get_sensex_spot()
            ltp = spot_data["ltp"]
            if ltp > 0:
                regime = classify_regime(spot_data)
                SESSION_STATE["regime"] = regime

                day_high = spot_data["high"] or ltp
                day_low = spot_data["low"] or ltp

                if regime == "ONE_WAY":
                    ce_trigger = day_high - 15
                    pe_trigger = day_low + 15
                else:
                    mid = (day_high + day_low) / 2
                    ce_trigger = round((mid + 75) / 50) * 50
                    pe_trigger = round((mid - 75) / 50) * 50

                cooldown_ok = (loop_start - SESSION_STATE["last_alert_ts"]) >= ALERT_COOLDOWN_SEC

                if regime != "CHOP" and cooldown_ok:
                    signal_side = None
                    trigger_lvl = None

                    if ltp >= ce_trigger and (
                        SESSION_STATE["last_signal_side"] != "CE"
                        or abs(ltp - (SESSION_STATE["last_trigger_level"] or 0)) >= MIN_RETRIGGER_PTS
                    ):
                        signal_side = "CE"
                        trigger_lvl = ce_trigger
                    elif ltp <= pe_trigger and (
                        SESSION_STATE["last_signal_side"] != "PE"
                        or abs(ltp - (SESSION_STATE["last_trigger_level"] or 0)) >= MIN_RETRIGGER_PTS
                    ):
                        signal_side = "PE"
                        trigger_lvl = pe_trigger

                    if signal_side:
                        contract = get_filtered_option(expiry, ltp, signal_side)
                        if contract:
                            send_telegram(format_risk_alert(signal_side, regime, ltp, trigger_lvl, contract))
                            SESSION_STATE["alert_count"] += 1
                            SESSION_STATE["last_alert_ts"] = time.time()
                            SESSION_STATE["last_signal_side"] = signal_side
                            SESSION_STATE["last_trigger_level"] = trigger_lvl

        except Exception as loop_err:
            print(f"Loop error: {loop_err}")

        elapsed = time.time() - loop_start
        time.sleep(max(0.5, POLL_INTERVAL_SEC - elapsed))


if __name__ == "__main__":
    run_bot()
