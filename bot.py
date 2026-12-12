import time
import datetime
from collections import deque
import pytz
import pyotp
import requests

# ==========================================
# 1. CREDENTIALS (APNA WORKING KEY DAALEIN)
# ==========================================
API_KEY = "eyJraWQiOiJaTUtjVXciLCJhbGciOiJFUzI1NiJ9.eyJleHAiOjI1ODU1MDA2MDcsImlhdCI6MTc5NzEwMDYwNywibmJmIjoxNzk3MTAwNjA3LCJzdWIiOiJ7XCJ0b2tlblJlZklkXCI6XCI3ZjgwMjlkOS1kMGNhLTQyN2ItYTJmNy1jNTU3ZTE4NTI2MjhcIixcInZlbmRvckludGVncmF0aW9uS2V5XCI6XCJlMzFmZjIzYjA4NmI0MDZjODg3NGIyZjZkODQ5NTMxM1wiLFwidXNlckFjY291bnRJZFwiOlwiM2ZhNmYxNTYtYzc4YS00NmM0LWI4ZGMtZmEwZTZhNWE3MGVlXCIsXCJkZXZpY2VJZFwiOlwiNDdkMzE5YjItNjliYi01M2VkLWI4NjEtYWFhZmEzNGQwNWE1XCIsXCJzZXNzaW9uSWRcIjpcImQ1MTkzY2E3LWNkOTctNGRkYS05YzM1LWNkYWFjZDIwMmFlOFwiLFwiYWRkaXRpb25hbERhdGFcIjpcIno1NC9NZzltdjE2WXdmb0gvS0EwYk9kdGJZbm9xN2JSckdCbVFSaHNGcTlSTkczdTlLa2pWZDNoWjU1ZStNZERhWXBOVi9UOUxIRmtQejFFQisybTdRPT1cIixcInJvbGVcIjpcImF1dGgtdG90cFwiLFwic291cmNlSXBBZGRyZXNzXCI6XCIyNDAxOjQ5MDA6OGZmODpjMDljOjQ1NGU6Zjc1MDo5MzU5OmM1ZDQsMTA0LjIzLjIxNi4yNDUsMzUuMjQxLjIzLjEyM1wiLFwidHdvRmFFeHBpcnlUc1wiOjI1ODU1MDA2MDc1NzIsXCJ2ZW5kb3JOYW1lXCI6XCJncm93d0FwaVwifSIsImlzcyI6ImFwZXgtYXV0aC1wcm9kLWFwcCJ9.hQpxVm8erYusTEc97VBgRJpgKSisJXpv-BgnAWMovfAVrJ-CVVc6YZpbtoqgEW2GxN86ttSNLQkUAkhdtHVO8Q"
TOTP_SECRET = "YT4BF5SAEYSRJL3XPPVBLSHGN2UUEYMJ"

TELEGRAM_TOKEN = "9254701206:AAEsOpiiYG0QGe7Ssw2HoEF1lOZx6cX6HjY"
CHAT_ID = "998531939"

# ==========================================
# 2. PROFIT & RISK SETTINGS
# ==========================================
MIN_BREAKOUT_GAP = 80       # Minimum points move required for a fresh wave
STOP_LOSS_POINTS = 90       # Index SL points from entry
TARGET_POINTS = 180         # 1:2 Risk-Reward Target in index points
TRAIL_TRIGGER = 100         # Profit points after which SL moves to cost/profit
COOLDOWN_SECONDS = 300      # 5 min gap between new entries to avoid candle noise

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
        return None, None, "NEUTRAL"

    data = res.json()
    strikes = data.get("payload", {}).get("strikes") or data.get("strikes", {})
    if not strikes:
        return None, None, "NEUTRAL"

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
    if pcr >= 1.15:
        bias = f"BULLISH (PCR: {pcr})"
    elif pcr <= 0.85:
        bias = f"BEARISH (PCR: {pcr})"
    else:
        bias = f"SIDEWAYS/RANGE (PCR: {pcr})"

    return ce_wall, pe_wall, bias

def get_sensex_ltp(token):
    url = "https://api.groww.in/v1/live-data/quote"
    params = {"exchange": "BSE", "segment": "CASH", "trading_symbol": "SENSEX"}
    res = requests.get(url, params=params, headers=get_headers(token), timeout=5)
    if res.status_code != 200:
        return None
    return res.json().get("payload", {}).get("last_price")

def is_before_market_close():
    now = datetime.datetime.now(IST)
    market_end = now.replace(hour=15, minute=30, second=0, microsecond=0)
    return now <= market_end

def allow_new_entries():
    now = datetime.datetime.now(IST)
    cutoff = now.replace(hour=15, minute=5, second=0, microsecond=0)
    return now <= cutoff

# ==========================================
# 4. UNLIMITED WAVE ENGINE
# ==========================================
start_time = time.time()
MAX_RUN_SECONDS = 5 * 3600 + 20 * 60

token = get_access_token()
if not token:
    print("Login failed. Check API_KEY and TOTP_SECRET.")
    exit(1)

expiry = get_nearest_expiry(token)
today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
ce_wall, pe_wall, oi_bias = get_oi_sentiment(token, expiry)
ltp = get_sensex_ltp(token)

# Rolling 15-minute price window (300 samples at 3-sec interval)
price_window = deque(maxlen=300)
if ltp:
    price_window.append(ltp)

send_telegram(
    f"SENSEX PRO BOT ACTIVE ({today_str})\n"
    f"Expiry: {expiry} | LTP: {ltp}\n"
    f"OI Bias: {oi_bias}\n"
    f"Major Resistance: {ce_wall} | Support: {pe_wall}\n"
    f"Mode: Unlimited Wave Breakouts + Trailing Exit",
    silent=True
)

last_oi_check = time.time()
last_signal_time = 0
signal_count = 0
active_trade = None  # Tracks current open alert for Target/SL/Trailing updates

while is_before_market_close() and (time.time() - start_time < MAX_RUN_SECONDS):
    try:
        # Refresh OI & PCR every 3 minutes
        if expiry and (time.time() - last_oi_check > 180):
            new_ce, new_pe, new_bias = get_oi_sentiment(token, expiry)
            if new_ce and new_pe:
                ce_wall, pe_wall, oi_bias = new_ce, new_pe, new_bias
            last_oi_check = time.time()

        ltp = get_sensex_ltp(token)
        if not ltp:
            time.sleep(3)
            continue

        # 1. Manage Active Trade (Target / Stop Loss / Trailing SL)
        if active_trade:
            side = active_trade["side"]
            entry = active_trade["entry"]
            sl = active_trade["sl"]
            target = active_trade["target"]
            strike = active_trade["strike"]

            if side == "CE":
                # Trail SL to entry + 20 once move crosses TRAIL_TRIGGER
                if ltp >= entry + TRAIL_TRIGGER and sl < entry + 20:
                    active_trade["sl"] = entry + 20
                    send_telegram(
                        f"TRAIL SL ({strike} CE): SENSEX +{round(ltp - entry)} pts!\n"
                        f"Move SL to {active_trade['sl']} (Risk-Free Trade)"
                    )
                if ltp >= target:
                    send_telegram(f"TARGET HIT ({strike} CE): Book Full Profit! SENSEX @ {ltp}")
                    active_trade = None
                elif ltp <= active_trade["sl"]:
                    status = "PROFIT LOCKED" if active_trade["sl"] > entry else "SL HIT"
                    send_telegram(f"{status} ({strike} CE): Exit @ SENSEX {ltp}")
                    active_trade = None

            elif side == "PE":
                if ltp <= entry - TRAIL_TRIGGER and sl > entry - 20:
                    active_trade["sl"] = entry - 20
                    send_telegram(
                        f"TRAIL SL ({strike} PE): SENSEX +{round(entry - ltp)} pts!\n"
                        f"Move SL to {active_trade['sl']} (Risk-Free Trade)"
                    )
                if ltp <= target:
                    send_telegram(f"TARGET HIT ({strike} PE): Book Full Profit! SENSEX @ {ltp}")
                    active_trade = None
                elif ltp >= active_trade["sl"]:
                    status = "PROFIT LOCKED" if active_trade["sl"] < entry else "SL HIT"
                    send_telegram(f"{status} ({strike} PE): Exit @ SENSEX {ltp}")
                    active_trade = None# 2. Scan for Unlimited Fresh Wave Breakouts (when no trade is active)
        if not active_trade and len(price_window) >= 40 and allow_new_entries():
            if time.time() - last_signal_time >= COOLDOWN_SECONDS:
                rolling_high = max(price_window)
                rolling_low = min(price_window)
                range_size = rolling_high - rolling_low

                # Bullish Breakout above 15-min High
                if ltp > rolling_high and range_size >= MIN_BREAKOUT_GAP:
                    signal_count += 1
                    atm_ce = int(round(ltp / 100) * 100)
                    sl_level = round(ltp - STOP_LOSS_POINTS, 1)
                    tgt_level = round(ltp + TARGET_POINTS, 1)
                    active_trade = {"side": "CE", "strike": atm_ce, "entry": ltp, "sl": sl_level, "target": tgt_level}
                    last_signal_time = time.time()
                    price_window.clear()

                    send_telegram(
                        f"SIGNAL #{signal_count}: BUY {atm_ce} CE\n"
                        f"SENSEX Breakout @ {ltp}\n"
                        f"Target: {tgt_level} (+{TARGET_POINTS} pts)\n"
                        f"Stop Loss: {sl_level} (-{STOP_LOSS_POINTS} pts)\n"
                        f"Market Bias: {oi_bias}"
                    )

                # Bearish Breakdown below 15-min Low
                elif ltp < rolling_low and range_size >= MIN_BREAKOUT_GAP:
                    signal_count += 1
                    atm_pe = int(round(ltp / 100) * 100)
                    sl_level = round(ltp + STOP_LOSS_POINTS, 1)
                    tgt_level = round(ltp - TARGET_POINTS, 1)
                    active_trade = {"side": "PE", "strike": atm_pe, "entry": ltp, "sl": sl_level, "target": tgt_level}
                    last_signal_time = time.time()
                    price_window.clear()

                    send_telegram(
                        f"SIGNAL #{signal_count}: BUY {atm_pe} PE\n"
                        f"SENSEX Breakdown @ {ltp}\n"
                        f"Target: {tgt_level} (-{TARGET_POINTS} pts)\n"
                        f"Stop Loss: {sl_level} (+{STOP_LOSS_POINTS} pts)\n"
                        f"Market Bias: {oi_bias}"
                    )

        price_window.append(ltp)
        time.sleep(3)

    except Exception as e:
        print("Error:", e)
        time.sleep(5)

print("Session finished cleanly.")
