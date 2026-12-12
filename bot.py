import time
import datetime
import pytz
import pyotp
import requests

# ==========================================
# 1. CREDENTIALS
# ==========================================
API_KEY = "eyJraWQiOiJaTUtjVXciLCJhbGciOiJFUzI1NiJ9.eyJleHAiOjI1ODU0MDk1NDgsImlhdCI6MTc5NzAwOTU0OCwibmJmIjoxNzk3MDA5NTQ4LCJzdWIiOiJ7XCJ0b2tlblJlZklkXCI6XCI1OTE2NmYwMC00ODM5LTQwODYtYmYyMS01YjQ4ZmU3YTZjYjNcIixcInZlbmRvckludGVncmF0aW9uS2V5XCI6XCJlMzFmZjIzYjA4NmI0MDZjODg3NGIyZjZkODQ5NTMxM1wiLFwidXNlckFjY291bnRJZFwiOlwiM2ZhNmYxNTYtYzc4YS00NmM0LWI4ZGMtZmEwZTZhNWE3MGVlXCIsXCJkZXZpY2VJZFwiOlwiYzA1ZjFhNzYtMTkzMS01NjdjLWE3ZmQtMzI4MmE2YzdlNDE2XCIsXCJzZXNzaW9uSWRcIjpcImIzNTExNWI3LWI0Y2EtNGIzNC05NzVlLTIzNTA4MzM4ODM4ZFwiLFwiYWRkaXRpb25hbERhdGFcIjpcIno1NC9NZzltdjE2WXdmb0gvS0EwYk9kdGJZbm9xN2JSckdCbVFSaHNGcTlSTkczdTlLa2pWZDNoWjU1ZStNZERhWXBOVi9UOUxIRmtQejFFQisybTdRPT1cIixcInJvbGVcIjpcImF1dGgtdG90cFwiLFwic291cmNlSXBBZGRyZXNzXCI6XCIyNDAxOjQ5MDA6OGZmODpjMDljOjc5OTE6OTA5Zjo4NjlhOjIyMzksMTcyLjY5LjIwMy4xMzUsMzUuMjQxLjIzLjEyM1wiLFwidHdvRmFFeHBpcnlUc1wiOjI1ODU0MDk1NDg3NDMsXCJ2ZW5kb3JOYW1lXCI6XCJncm93d0FwaVwifSIsImlzcyI6ImFwZXgtYXV0aC1wcm9kLWFwcCJ9.t3FQkBU4Q3mwM7Tc-1sApQKJCllsZCV9MrHLEtxeZZ-Fn1wBYv27TJ9p69CH9cmZboqewMFyGD5o8Hzm1g0-6w"
TOTP_SECRET = "YT4BF5SAEYSRJL3XPPVBLSHGN2UUEYMJ"

TELEGRAM_TOKEN = "9254701206:AAEsOpiiYG0QGe7Ssw2HoEF1lOZx6cX6HjY"
CHAT_ID = "998531939"

IST = pytz.timezone("Asia/Kolkata")

# ==========================================
# 2. HELPER FUNCTIONS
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

def get_dynamic_oi_levels(token, expiry_date):
    url = "https://api.groww.in/v1/option-chain/exchange/BSE/underlying/SENSEX"
    params = {"expiry_date": expiry_date}
    res = requests.get(url, params=params, headers=get_headers(token), timeout=10)
    if res.status_code != 200:
        return None, None

    data = res.json()
    strikes = data.get("payload", {}).get("strikes") or data.get("strikes", {})
    if not strikes:
        return None, None

    max_ce_oi, ce_level = -1, None
    max_pe_oi, pe_level = -1, None

    for strike_str, s_data in strikes.items():
        strike = float(strike_str)
        ce_oi = s_data.get("CE", {}).get("open_interest", 0)
        pe_oi = s_data.get("PE", {}).get("open_interest", 0)
        if ce_oi > max_ce_oi:
            max_ce_oi, ce_level = ce_oi, strike
        if pe_oi > max_pe_oi:
            max_pe_oi, pe_level = pe_oi, strike

    return ce_level, pe_level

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

# ==========================================
# 3. CLOUD SESSION RUNNER
# ==========================================
start_time = time.time()
MAX_RUN_SECONDS = 5 * 3600 + 20 * 60  # 5 hours 20 mins (GitHub limit is 6 hrs)

token = get_access_token()
if not token:
    print("Login failed. Check API_KEY and TOTP_SECRET.")
    exit(1)

expiry = get_nearest_expiry(token)
today_str = datetime.datetime.now(IST).strftime("%Y-%m-%d")
send_telegram(f"GitHub Cloud Bot active ({today_str})\nExpiry: {expiry}", silent=True)

ce_level, pe_level = None, None
last_oi_check = 0
triggered_alerts = set()

while is_before_market_close() and (time.time() - start_time < MAX_RUN_SECONDS):
    try:
        if expiry and (time.time() - last_oi_check > 180 or ce_level is None):
            new_ce, new_pe = get_dynamic_oi_levels(token, expiry)
            if new_ce and new_pe and (new_ce, new_pe) != (ce_level, pe_level):
                ce_level, pe_level = new_ce, new_pe
                triggered_alerts.clear()
                send_telegram(f"Levels Updated:\nCE Resistance: {ce_level}\nPE Support: {pe_level}", silent=True)
            last_oi_check = time.time()

        ltp = get_sensex_ltp(token)
        if ltp and ce_level and pe_level:
            print(f"SENSEX: {ltp} | PE: {pe_level} | CE: {ce_level}")
            if ltp >= ce_level and "CE" not in triggered_alerts:
                send_telegram(f"AUTO CE SIGNAL: SENSEX above {ce_level} (LTP: {ltp})")
                triggered_alerts.add("CE")
            elif ltp <= pe_level and "PE" not in triggered_alerts:
                send_telegram(f"AUTO PE SIGNAL: SENSEX below {pe_level} (LTP: {ltp})")
                triggered_alerts.add("PE")

        time.sleep(3)
    except Exception as e:
        print("Error:", e)
        time.sleep(5)

print("Session finished cleanly.")
