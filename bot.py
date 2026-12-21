import os
import time
import uuid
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

# --- AUTO-EXECUTION & RISK SWITCH ---
LIVE_TRADING = True        # LINE 20: Keep False for Paper Mode; set True ONLY to place real Groww orders
LOT_SIZE = 20               # BSE SENSEX 1 lot = 20 qty
DEFAULT_LOTS = 5            # 5 lots = 100 qty
ORDER_QTY = LOT_SIZE * DEFAULT_LOTS
OPT_SL_PTS = 25.0           # -₹2,500 max risk on 100 qty
OPT_T1_PTS = 37.5           # +₹3,750 target on 100 qty
MAX_DAILY_LOSS = 6000       # Hard daily loss cap (-₹6,000)

# --- SPEED & REGIME SETTINGS ---
POLL_INTERVAL_SEC = 5       # Fast 5-second live scan
REGIME_WINDOW_SEC = 1200    # 20-minute rolling window for Range & Trend Efficiency
REGIME_COOLDOWN_SEC = 60    # Prevent instant back-to-back regime flips
SPOT_SL_TWO_WAY = 105.0     # Spot SL for TWO-WAY swing
SPOT_SL_ONE_WAY = 115.0     # Spot SL for ONE-WAY trend

# --- PERSISTENT HTTP SESSIONS ---
groww_session = requests.Session()
tg_session = requests.Session()

# --- STATE TRACKING ---
price_history = deque()
current_regime = None
last_regime_ts = 0
signal_counter = 0
active_trade = None
pending_signal = None
last_exit_ts = 0
daily_pnl_inr = 0.0
kill_switch_hit = False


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

    days_ahead = (3 - today.weekday()) % 7
    return (today + timedelta(days=days_ahead)).strftime("%Y-%m-%d")


def get_oi_summary(expiry: str, spot: float):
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


def get_option_contract_for_order(expiry: str, strike: int, opt_type: str):
    try:
        url = f"{GROWW_BASE}/option-chain/exchange/BSE/underlying/SENSEX"
        resp = groww_session.get(url, params={"expiry_date": expiry}, timeout=5)
        if resp.status_code != 200:
            return None
        strikes = resp.json().get("payload", resp.json()).get("strikes", {})
        s_data = strikes.get(str(strike)) or strikes.get(str(float(strike)))
        if not s_data or not s_data.get(opt_type):
            return None
        leg = s_data[opt_type]
        return {
            "trading_symbol": leg.get("trading_symbol"),
            "ltp": float(leg.get("ltp", 0)),
        }
    except Exception as e:
        print(f"Contract fetch error: {e}")
        return None
 def place_groww_entry_and_oco(trading_symbol: str, entry_ltp: float):
    ref_entry = f"ENT-{uuid.uuid4().hex[:10].upper()}"
    sl_trig = round(max(1.0, entry_ltp - OPT_SL_PTS), 1)
    t1_trig = round(entry_ltp + OPT_T1_PTS, 1)

    if not LIVE_TRADING:
        send_telegram(
            f"[PAPER ORDER] BUY {ORDER_QTY} {trading_symbol} @ ₹{entry_ltp:.2f}\n"
            f"SL: ₹{sl_trig:.1f} (-₹2,500) | T1: ₹{t1_trig:.1f} (+₹3,750)"
        )
        return {"entry_id": ref_entry, "oco_id": None}

    order_headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-API-VERSION": "1.0",
    }

    order_payload = {
        "trading_symbol": trading_symbol,
        "quantity": ORDER_QTY,
        "validity": "DAY",
        "exchange": "BSE",
        "segment": "FNO",
        "product": "NRML",
        "order_type": "MARKET",
        "transaction_type": "BUY",
        "order_reference_id": ref_entry,
    }
    r_ord = groww_session.post(
        f"{GROWW_BASE}/order/create",
        headers=order_headers,
        json=order_payload,
        timeout=5,
    )
    if r_ord.status_code != 200:
        raise RuntimeError(f"HTTP {r_ord.status_code}: {r_ord.text}")

    sl_limit = round(max(0.5, sl_trig - 2.0), 1)
    ref_oco = f"OCO-{uuid.uuid4().hex[:10].upper()}"
    oco_payload = {
        "reference_id": ref_oco,
        "smart_order_type": "OCO",
        "segment": "FNO",
        "exchange": "BSE",
        "product_type": "NRML",
        "duration": "DAY",
        "trading_symbol": trading_symbol,
        "quantity": ORDER_QTY,
        "net_position_quantity": ORDER_QTY,
        "transaction_type": "SELL",
        "target": {"trigger_price": f"{t1_trig:.2f}", "order_type": "LIMIT", "price": f"{t1_trig:.2f}"},
        "stop_loss": {"trigger_price": f"{sl_trig:.2f}", "order_type": "SL", "price": f"{sl_limit:.2f}"},
    }
    r_oco = groww_session.post(
        f"{GROWW_BASE}/order/smart/create",
        headers=order_headers,
        json=oco_payload,
        timeout=5,
    )
    if r_oco.status_code != 200:
        raise RuntimeError(f"OCO HTTP {r_oco.status_code}: {r_oco.text}")
    oco_id = r_oco.json().get("payload", r_oco.json()).get("smart_order_id")

    send_telegram(
        f"✅ LIVE ORDER PLACED: BUY {ORDER_QTY} {trading_symbol} @ ~₹{entry_ltp:.2f}\n"
        f"🛡 Broker OCO Active | SL: ₹{sl_trig:.1f} | Target: ₹{t1_trig:.1f}"
    )
    return {"entry_id": ref_entry, "oco_id": oco_id}
       



def compute_regime(now_ts: float, ltp: float):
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
    global current_regime, last_regime_ts, signal_counter, active_trade, pending_signal
    global last_exit_ts, daily_pnl_inr, kill_switch_hit

    token = get_groww_access_token()
    groww_session.headers.update({
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    })

    expiry = get_nearest_expiry()
    spot_init = get_sensex_spot()
    pcr, bias, res_lvl, sup_lvl = get_oi_summary(expiry, spot_init)
    mode_tag = "LIVE AUTO" if LIVE_TRADING else "PAPER MODE"

    send_telegram(
        f"SENSEX ADAPTIVE BOT ACTIVE ({now_ist().strftime('%Y-%m-%d')}) [{mode_tag}]\n"
        f"Expiry: {expiry} | LTP: {spot_init:.2f}\n"
        f"OI Bias: {bias} (PCR: {pcr})\n"
        f"Resistance: {res_lvl:.1f} | Support: {sup_lvl:.1f}\n"
        f"Risk: {DEFAULT_LOTS} Lots ({ORDER_QTY} qty) | Max Daily Loss: -₹{MAX_DAILY_LOSS:,}"
    )

    market_close = dtime(15, 25)
    market_open = dtime(9, 15)

    while True:
        current_dt = now_ist()
        if current_dt.time() >= market_close:
            send_telegram(
                f"🏁 SESSION CLOSED (3:25 PM IST)\nTotal Signals: {signal_counter} | Est. P&L: ₹{daily_pnl_inr:,.0f}"
            )
            break

        if kill_switch_hit:
            time.sleep(30)
            continue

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

            # 1. Market Regime updates (60s cooldown)
            if regime != current_regime and r_range > 0 and (loop_start - last_regime_ts) >= REGIME_COOLDOWN_SEC:
                current_regime = regime
                last_regime_ts = loop_start
                send_telegram(format_regime_msg(regime, r_range, efficiency))

            # 2. Manage Active Trade (Single RISK-FREE / Profit Locked / Target / SL)
            if active_trade is not None:
                side = active_trade["side"]
                strike = active_trade["strike"]
                entry = active_trade["entry"]
                sl = active_trade["sl"]
                sl_pts = active_trade["sl_pts"]
                target = active_trade["target"]

                profit_pts = (ltp - entry) if side == "CE" else (entry - ltp)

                if not active_trade["risk_free"] and profit_pts >= 75:
                    new_sl = round(entry + 20, 1) if side == "CE" else round(entry - 20, 1)
                    active_trade["sl"] = new_sl
                    active_trade["risk_free"] = True
                    send_telegram(
                        f"RISK-FREE ({strike} {side}): +{int(round(profit_pts))} pts | SL -> {new_sl:.1f}"
                    )

                elif active_trade["mode"] == "TWO_WAY" and (
                    (side == "CE" and ltp >= target) or (side == "PE" and ltp <= target)
                ):
                    est_pnl = OPT_T1_PTS * ORDER_QTY
                    daily_pnl_inr += est_pnl
                    send_telegram(
                        f"TWO-WAY TARGET HIT (+{int(round(profit_pts))} pts) ({strike} {side}): Exit @ {ltp:.2f} | Day P&L: ₹{daily_pnl_inr:,.0f}"
                    )
                    active_trade = None
                    last_exit_ts = loop_start

                elif (side == "CE" and ltp <= sl) or (side == "PE" and ltp >= sl):
                    if active_trade["risk_free"]:
                        est_pnl = 10.0 * ORDER_QTY
                        daily_pnl_inr += est_pnl
                        send_telegram(
                            f"PROFIT LOCKED (+20 pts) ({strike} {side}): Exit @ {ltp:.2f} | Day P&L: ₹{daily_pnl_inr:,.0f}"
                        )
                    else:
                        est_pnl = -OPT_SL_PTS * ORDER_QTY
                        daily_pnl_inr += est_pnl
                        send_telegram(
                            f"SL HIT (-{int(sl_pts)} pts) ({strike} {side}): Exit @ {ltp:.2f} | Day P&L: ₹{daily_pnl_inr:,.0f}"
                        )
                    active_trade = None
                    last_exit_ts = loop_start

                    if daily_pnl_inr <= -MAX_DAILY_LOSS:
                        kill_switch_hit = True
                        send_telegram(
                            f"🛑 DAILY KILL-SWITCH HIT (₹{daily_pnl_inr:,.0f} <= -₹{MAX_DAILY_LOSS:,}). Trading paused for today."
                        )

            # 3. Confirmed Entry Logic (Pending Setup -> Confirmation -> Entry Alert + Order)
            elif regime != "CHOP" and (loop_start - last_exit_ts) >= 90 and len(price_history) >= 12:
                if pending_signal is not None:
                    p_side = pending_signal["side"]
                    p_extreme = pending_signal["extreme"]
                    p_mode = pending_signal["mode"]

                    if (loop_start - pending_signal["ts"]) > 45:
                        pending_signal = None
                    else:
                        confirmed = False
                        if p_mode == "TWO_WAY":
                            if p_side == "PE":
                                pending_signal["extreme"] = max(p_extreme, ltp)
                                if ltp <= (pending_signal["extreme"] - 15):
                                    confirmed = True
                            else:
                                pending_signal["extreme"] = min(p_extreme, ltp)
                                if ltp >= (pending_signal["extreme"] + 15):
                                    confirmed = True
                        else:
                            if (p_side == "CE" and ltp >= pending_signal["level"]) or (
                                p_side == "PE" and ltp <= pending_signal["level"]
                            ):
                                pending_signal["ticks"] += 1
                                if pending_signal["ticks"] >= 2:
                                    confirmed = True
                            else:
                                pending_signal = None

                        if confirmed:
                            signal_counter += 1
                            atm_strike = int(round(ltp / 100) * 100)
                            sl_pts = SPOT_SL_TWO_WAY if p_mode == "TWO_WAY" else SPOT_SL_ONE_WAY
                            target_pts = pending_signal["target_pts"]

                            if p_side == "CE":
                                target_price = round(ltp + target_pts, 1)
                                sl_price = round(ltp - sl_pts, 1)
                                t_label, sl_label = f"+{int(target_pts)} pts", f"-{int(sl_pts)} pts"
                            else:
                                target_price = round(ltp - target_pts, 1)
                                sl_price = round(ltp + sl_pts, 1)
                                t_label, sl_label = f"-{int(target_pts)} pts", f"+{int(sl_pts)} pts"

                            active_trade = {
                                "side": p_side,
                                "strike": atm_strike,
                                "entry": ltp,
                                "target": target_price,
                                "sl": sl_price,
                                "sl_pts": sl_pts,
                                "mode": p_mode,
                                "risk_free": False,
                            }

                            if p_mode == "ONE_WAY":
                                pcr_live, bias_live, _, _ = get_oi_summary(expiry, ltp)
                                send_telegram(
                                    f"SIGNAL #{signal_counter} [CONFIRMED ONE-WAY]: BUY {atm_strike} {p_side} @ {ltp:.2f}\n"
                                    f"Target: Uncapped Trail (T1 @ {target_price:.1f})\n"
                                    f"Stop Loss: {sl_price:.1f} ({sl_label}) | {bias_live} (PCR: {pcr_live})"
                                )
                            else:
                                send_telegram(
                                    f"SIGNAL #{signal_counter} [CONFIRMED SWING]: BUY {atm_strike} {p_side} @ {ltp:.2f}\n"
                                    f"{pending_signal['reason']} -> Book Target: {target_price:.1f} ({t_label})\n"
                                    f"Stop Loss: {sl_price:.1f} ({sl_label})"
                                )

                            # Trigger Paper or Live Auto-Order
                            contract = get_option_contract_for_order(expiry, atm_strike, p_side)
                            if contract and contract.get("trading_symbol") and contract["ltp"] > 0:
                                try:
                                    place_groww_entry_and_oco(contract["trading_symbol"], contract["ltp"])
                                except Exception as ord_err:
                                    send_telegram(f"⚠️ ORDER ERROR ({contract['trading_symbol']}): {ord_err}")

                            pending_signal = None

                else:
                    if regime == "TWO_WAY":
                        if ltp >= (r_high - 25) and ltp < r_high:
                            pending_signal = {
                                "side": "PE",
                                "mode": "TWO_WAY",
                                "reason": "Top Rejection Confirmed",
                                "extreme": ltp,
                                "target_pts": round(max(110.0, r_range * 0.85), 1),
                                "ts": loop_start,
                                "ticks": 0,
                            }
                        elif ltp <= (r_low + 25) and ltp > r_low:
                            pending_signal = {
                                "side": "CE",
                                "mode": "TWO_WAY",
                                "reason": "Bottom Bounce Confirmed",
                                "extreme": ltp,
                                "target_pts": round(max(110.0, r_range * 0.85), 1),
                                "ts": loop_start,
                                "ticks": 0,
                            }
                    elif regime == "ONE_WAY":
                        if ltp >= (r_high - 10):
                                                        pending_signal = {
                                "side": "PE",
                                "mode": "ONE_WAY",
                                "reason": "Breakdown Confirmed",
                                "level": r_low + 10,
                                "extreme": ltp,
                                "target_pts": 130.0,
                                "ts": loop_start,
                                "ticks": 1,
                            }

        except Exception as loop_err:
            print(f"Loop error: {loop_err}")

        elapsed = time.time() - loop_start
        time.sleep(max(0.5, POLL_INTERVAL_SEC - elapsed))


if __name__ == "__main__":
    run_bot()

