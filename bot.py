import os
import time
import datetime
from collections import deque
import pytz
import pyotp
import requests

# ==========================================
# 1. CREDENTIALS (READ FROM GITHUB SECRETS)
# ==========================================
API_KEY = os.environ.get("API_KEY")
TOTP_SECRET = os.environ.get("TOTP_SECRET")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
CHAT_ID = "998531939"

# ==========================================
# 2. REGIME & RISK SETTINGS
# ==========================================
COOLDOWN_SECONDS = 300       # 5-min pause after trade exit
RUNNER_TRAIL_GAP = 75        # Uncapped trailing stop gap in One-Way Trend mode
BREAKEVEN_TRIGGER = 75       # Lock breakeven + 20 pts once +75 pts in profit

IST = pytz.timezone("Asia/Kolkata")

# ==========================================
# 3. HELPER FUNCTIONS
# ==========================================
def send_telegram(message, silent=False):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    try:
        requests.post(
            url,
            json={"chat_id": CHAT_ID, "text": message, "disable_notification": silent},
            timeout=5
        )
    except Exception as e:
        print("Telegram error:", e)

def get_access_token():
    totp = pyotp.TOTP(TOTP_SECRET).now()
    url = "https://api.groww.in/v1/token/api/access"
    headers = {
        "Authorization": f"Bearer {API_KEY}",
        "Content-Type": "application/json"
    }
    res = requests.post(url, json={"key_type": "totp", "totp": totp}, headers=headers, timeout=10)
    data = res.json()
    return data.get("token") or data.get("payload", {}).get("token")

def get_headers(token):
    return {
        "Accept": "application/json",
        "Authorization": f"Bearer {token}",
        "X-API-VERSION": "1.0"
    }

def get_nearest_expiry(token):
    now = datetime.datetime.now(IST)
    url = "https://api.groww.in/v1/historical/expiries"
    params = {"exchange": "BSE", "underlying_symbol": "SENSEX", "year": now.year, "month": now.month}
    res = requests.get(url, params=params, headers=get_headers(token), timeout=10)
    if res.status_code != 200:
        return None
    expiries = res.json().get("payload", {}).get("expiries", [])
    today_str = now.strftime("%Y-%m-%d")
    upcoming = [e for e in expiries if e >= today_str]
    return upcoming[0] if upcoming else (expiries[0] if expiries else None)

def get_oi_sentiment(token, expiry_date):
    url = "https://api.groww.in/v1/option-chain/exchange/BSE/underlying/SENSEX"
    params = {"expiry_date": expiry_date}
    res = requests.get(url, params=params, headers=get_headers(token), timeout=10)
    if res.status_code != 200:
        return None, None, 1.0, "NEUTRAL"

    data = res.json()
    strikes = data.get("payload", {}).get("strikes") or data.get("strikes", {})
    if not strikes:
        return None, None, 1.0, "NEUTRAL"

    max_ce_oi, ce_wall = -1, None
    max_pe_oi, pe_wall = -1, None
    total_ce_oi, total_pe_oi = 0, 0

    for strike_str, s_data in strikes.items():
        strike = float(strike_str)
        ce_oi = s_data.get("CE", {}).get("open_interest", 0)
        pe_oi = s_data.get("PE", {}).get("open_interest", 0)
        total_ce_oi += ce_oi
        total_pe_oi += pe_oi

        if ce_oi > max_ce_oi:
            max_ce_oi, ce_wall = ce_oi, strike
        if pe_oi > max_pe_oi:
            max_pe_oi, pe_wall = pe_oi, strike

    pcr = round(total_pe_oi / total_ce_oi, 2) if total_ce_oi > 0 else 1.0
    if pcr >= 1.08:
        bias = f"BULLISH (PCR: {pcr})"
    elif pcr <= 0.92:
        bias = f"BEARISH (PCR: {pcr})"
    else:
        bias = f"NEUTRAL (PCR: {pcr})"

    return ce_wall, pe_wall, pcr, bias

def get_sensex_ltp(token):
    url = "https://api.groww.in/v1/live-data/quote"
    params = {"exchange": "BSE", "segment": "CASH", "trading_symbol": "SENSEX"}
    res = requests.get(url, params=params, headers=get_headers(token), timeout=5)
    if res.status_code != 200:
        return None
    return res.json().get("payload", {}).get("last_price")

def classify_market_regime(prices, session_open):
    """
    Classifies live price action into ONE_WAY, TWO_WAY, or CHOP
    using Kaufman Efficiency Ratio (Net Move / Total Path) + Range Size.
    """
    pts = list(prices)
    r_high = max(pts)
    r_low = min(pts)
    swing_range = r_high - r_low

    # Sample every 10th tick (~30 sec) to filter micro-tick noise
    sampled = pts[::10] if len(pts) >= 20 else pts
    net_move = abs(sampled[-1] - sampled[0])
    total_path = sum(abs(sampled[i] - sampled[i - 1]) for i in range(1, len(sampled)))
    efficiency = round(net_move / total_path, 2) if total_path > 0 else 0.0
    day_drift = abs(pts[-1] - session_open) if session_open else net_move

    if (efficiency >= 0.50 and swing_range >= 95) or (day_drift >= 160 and efficiency >= 0.42):
        return "ONE_WAY", swing_range, efficiency
    elif swing_range >= 130 and efficiency < 0.50:
        return "TWO_WAY", swing_range, efficiency
    else:
        return "CHOP", swing_range, efficiency

def is_before_market_close():
    now = datetime.datetime.now(IST)
    return now <= now.replace(hour=15, minute=30, second=0, microsecond=0)

def allow_new_entries():
    now = datetime.datetime.now(IST)
    return now <= now.replace(hour=15, minute=5, second=0, microsecond=0)

def is_eod_squareoff():
    now = datetime.datetime.now(IST)
    return now >= now.replace(hour=15, minute=22, second=0, microsecond=0)

# ==========================================
# 4. REGIME-ADAPTIVE UNLIMITED WAVE ENGINE
# ==========================================
start_time = time.time()
MAX_RUN_SECONDS = 5 * 3600 + 20 * 60

token = get_access_token()
if not token:
    print("Login failed. Check API_KEY and TOTP_SECRET.")
    exit(1)

expiry = get_nearest_expiry(token)
today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
ce_wall, pe_wall, pcr, oi_bias = get_oi_sentiment(token, expiry)
ltp = get_sensex_ltp(token)
session_open = ltp

price_window = deque(maxlen=400)  # ~20-min rolling window
if ltp:
    price_window.append(ltp)

send_telegram(
    f"SENSEX ADAPTIVE BOT ACTIVE ({today_str})\n"
    f"Expiry: {expiry} | LTP: {ltp}\n"
    f"OI Bias: {oi_bias}\n"
    f"Resistance: {ce_wall} | Support: {pe_wall}\n"
    f"Regimes: ONE-WAY (Uncapped Trail) | TWO-WAY (Swing Book) | CHOP (Auto-Pause)",
    silent=True
)

last_oi_check = time.time()
cooldown_until = 0
signal_count = 0
active_trade = None
last_announced_regime = None

while is_before_market_close() and (time.time() - start_time < MAX_RUN_SECONDS):
    try:
        if expiry and (time.time() - last_oi_check > 180):
            new_ce, new_pe, new_pcr, new_bias = get_oi_sentiment(token, expiry)
            if new_ce and new_pe:
                ce_wall, pe_wall, pcr, oi_bias = new_ce, new_pe, new_pcr, new_bias
            last_oi_check = time.time()

        ltp = get_sensex_ltp(token)
        if not ltp:
            time.sleep(3)
            continue

        if not session_open:
            session_open = ltp

        # 1. Manage Active Trade (Mode-Specific Exit Logic)
        if active_trade:
            side = active_trade["side"]
            entry = active_trade["entry"]
            strike = active_trade["strike"]
            mode = active_trade["mode"]

            if side == "CE":
                if ltp > active_trade["peak"]:
                    active_trade["peak"] = ltp
                gain = ltp - entry
                peak_gain = active_trade["peak"] - entry

                # Breakeven lock
                if gain >= BREAKEVEN_TRIGGER and active_trade["sl"] < entry + 20:
                    active_trade["sl"] = round(entry + 20, 1)
                    send_telegram(f"RISK-FREE ({strike} CE): +{round(gain)} pts | SL -> {active_trade['sl']}")

                # TWO-WAY mode: take full fixed profit before market swings back
                if mode == "TWO_WAY" and ltp >= active_trade["t1"]:
                    send_telegram(f"TWO-WAY TARGET HIT ({strike} CE @ {ltp}): Book Full +{round(gain)} pts!")
                    cooldown_until = time.time() + COOLDOWN_SECONDS
                    active_trade = None

                # ONE-WAY mode: book 50% at T1, let runner trail uncapped
                elif mode == "ONE_WAY":
                    if gain >= 130 and not active_trade["t1_hit"]:
                        active_trade["t1_hit"] = True
                        active_trade["sl"] = round(entry + 65, 1)
                        send_telegram(f"T1 HIT ({strike} CE @ {ltp}): Book 50% (+130) | Uncapped Trail -> {active_trade['sl']}")

                    if active_trade["t1_hit"]:
                        trail_sl = round(active_trade["peak"] - RUNNER_TRAIL_GAP, 1)
                        if trail_sl > active_trade["sl"]:
                            active_trade["sl"] = trail_sl
                            if round(peak_gain) - active_trade["last_notified"] >= 60:
                                active_trade["last_notified"] = round(peak_gain)
                                send_telegram(f"ONE-WAY RUNNER ({strike} CE): +{round(peak_gain)} pts | SL -> {active_trade['sl']}")

                if active_trade:
                    if is_eod_squareoff():
                        send_telegram(f"EOD EXIT ({strike} CE @ {ltp}): Net {round(gain):+} pts")
                        active_trade = None
                    elif ltp <= active_trade["sl"]:
                        net = round(active_trade["sl"] - entry)
                        tag = f"PROFIT LOCKED (+{net} pts)" if net > 0 else f"SL HIT ({net} pts)"
                        send_telegram(f"{tag} ({strike} CE): Exit @ {ltp}")
                        cooldown_until = time.time() + COOLDOWN_SECONDS
                        active_trade = None

            elif side == "PE":
                if ltp < active_trade["peak"]:
                    active_trade["peak"] = ltp
                gain = entry - ltp
                peak_gain = entry - active_trade["peak"]

                if gain >= BREAKEVEN_TRIGGER and active_trade["sl"] > entry - 20:
                    active_trade["sl"] = round(entry - 20, 1)
                    send_telegram(f"RISK-FREE ({strike} PE): +{round(gain)} pts | SL -> {active_trade['sl']}")

                if mode == "TWO_WAY" and ltp <= active_trade["t1"]:
                    send_telegram(f"TWO-WAY TARGET HIT ({strike} PE @ {ltp}): Book Full +{round(gain)} pts!")
                    cooldown_until = time.time() + COOLDOWN_SECONDS
                    active_trade = None

                elif mode == "ONE_WAY":
                    if gain >= 130 and not active_trade["t1_hit"]:
                        active_trade["t1_hit"] = True
                        active_trade["sl"] = round(entry - 65, 1)
                        send_telegram(f"T1 HIT ({strike} PE @ {ltp}): Book 50% (+130) | Uncapped Trail -> {active_trade['sl']}")

                    if active_trade["t1_hit"]:
                        trail_sl = round(active_trade["peak"] + RUNNER_TRAIL_GAP, 1)
                        if trail_sl < active_trade["sl"]:
                            active_trade["sl"] = trail_sl
                            if round(peak_gain) - active_trade["last_notified"] >= 60:
                                active_trade["last_notified"] = round(peak_gain)
                                send_telegram(f"ONE-WAY RUNNER ({strike} PE): +{round(peak_gain)} pts | SL -> {active_trade['sl']}")

                if active_trade:
                    if is_eod_squareoff():
                        send_telegram(f"EOD EXIT ({strike} PE @ {ltp}): Net {round(gain):+} pts")
                        active_trade = None
                    elif ltp >= active_trade["sl"]:
                        net = round(entry - active_trade["sl"])
                        tag = f"PROFIT LOCKED (+{net} pts)" if net > 0 else f"SL HIT ({net} pts)"
                        send_telegram(f"{tag} ({strike} PE): Exit @ {ltp}")
                        cooldown_until = time.time() + COOLDOWN_SECONDS
                        active_trade = None

        # 2. Classify Live Regime & Scan for Unlimited Adaptive Waves
        if len(price_window) >= 60:
            regime, swing_range, efficiency = classify_market_regime(price_window, session_open)

            # Notify silently only when market character shifts
            if regime != last_announced_regime:
                last_announced_regime = regime
                send_telegram(
                    f"MARKET REGIME: {regime}\n"
                    f"20m Range: {round(swing_range)} pts | Trend Efficiency: {efficiency}\n"
                    f"Action: {'Uncapped Trend Waves' if regime == 'ONE_WAY' else ('Range-Edge Reversals' if regime == 'TWO_WAY' else 'Paused (Avoiding Chop)')}",
                    silent=True
                )

            if not active_trade and allow_new_entries() and time.time() >= cooldown_until:
                r_high = max(price_window)
                r_low = min(price_window)
                mid_point = (r_high + r_low) / 2

                # REGIME 1: ONE-WAY TREND -> Breakout + Uncapped Runner
                if regime == "ONE_WAY":
                    sl_pts = 115
                    if ltp >= r_high + 15 and pcr >= 0.96:
                        signal_count += 1
                        atm_ce = int(round(ltp / 100) * 100)
                        active_trade = {
                            "mode": "ONE_WAY", "side": "CE", "strike": atm_ce,
                            "entry": ltp, "peak": ltp, "sl": round(ltp - sl_pts, 1),
                            "t1": round(ltp + 130, 1), "t1_hit": False, "last_notified": 130
                        }
                        price_window.clear()
                        send_telegram(
                            f"SIGNAL #{signal_count} [ONE-WAY TREND]: BUY {atm_ce} CE @ {ltp}\n"
                            f"Target: Uncapped Trail (T1 @ {active_trade['t1']})\n"
                            f"Stop Loss: {active_trade['sl']} (-{sl_pts} pts) | {oi_bias}"
                        )

                    elif ltp <= r_low - 15 and pcr <= 1.04:
                        signal_count += 1
                        atm_pe = int(round(ltp / 100) * 100)
                        active_trade = {
                            "mode": "ONE_WAY", "side": "PE", "strike": atm_pe,
                            "entry": ltp, "peak": ltp, "sl": round(ltp + sl_pts, 1),
                            "t1": round(ltp - 130, 1), "t1_hit": False, "last_notified": 130
                        }
                        price_window.clear()
                        send_telegram(
                            f"SIGNAL #{signal_count} [ONE-WAY TREND]: BUY {atm_pe} PE @ {ltp}\n"
                            f"Target: Uncapped Trail (T1 @ {active_trade['t1']})\n"
                            f"Stop Loss: {active_trade['sl']} (+{sl_pts} pts) | {oi_bias}"
                        )

                # REGIME 2: TWO-WAY SWING -> Fade Rejections Back Toward Range Mid/Opposite Side
                elif regime == "TWO_WAY":
                    sl_pts = 105
                    tgt_pts = round(min(160, max(110, swing_range * 0.75)), 1)
                    recent_peak = max(list(price_window)[-25:])
                    recent_trough = min(list(price_window)[-25:])

                    # Rejection from top of wide two-way swing -> Buy PE
                    if recent_peak >= r_high - 15 and ltp <= recent_peak - 35 and ltp > mid_point:
                        signal_count += 1
                        atm_pe = int(round(ltp / 100) * 100)
                        active_trade = {
                            "mode": "TWO_WAY", "side": "PE", "strike": atm_pe,
                            "entry": ltp, "peak": ltp, "sl": round(ltp + sl_pts, 1),
                            "t1": round(ltp - tgt_pts, 1), "t1_hit": False, "last_notified": 0
                        }
                        price_window.clear()
                        send_telegram(
                            f"SIGNAL #{signal_count} [TWO-WAY SWING]: BUY {atm_pe} PE @ {ltp}\n"
                            f"Top Rejection Fade -> Book Target: {active_trade['t1']} (-{tgt_pts} pts)\n"
                            f"Stop Loss: {active_trade['sl']} (+{sl_pts} pts)"
                        )

                    # Bounce from bottom of wide two-way swing -> Buy CE
                    elif recent_trough <= r_low + 15 and ltp >= recent_trough + 35 and ltp < mid_point:
                        signal_count += 1
                        atm_ce = int(round(ltp / 100) * 100)
                        active_trade = {
                            "mode": "TWO_WAY", "side": "CE", "strike": atm_ce,
                            "entry": ltp, "peak": ltp, "sl": round(ltp - sl_pts, 1),
                            "t1": round(ltp + tgt_pts, 1), "t1_hit": False, "last_notified": 0
                        }
                        price_window.clear()
                        send_telegram(
                            f"SIGNAL #{signal_count} [TWO-WAY SWING]: BUY {atm_ce} CE @ {ltp}\n"
                            f"Bottom Bounce Fade -> Book Target: {active_trade['t1']} (+{tgt_pts} pts)\n"
                            f"Stop Loss: {active_trade['sl']} (-{sl_pts} pts)"
                        )

                # REGIME 3: CHOP -> Automatically stays flat (zero signals) until price breaks out

        price_window.append(ltp)
        time.sleep(3)

    except Exception as e:
        print("Error:", e)
        time.sleep(5)

print("Session finished cleanly.")
