import requests
import time
import pandas as pd
import os
from datetime import datetime, timedelta

# --- CONFIG ---
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

SR_FILE = "sr_levels.txt"
CSV_FILE = "oi_history.csv"

INTERVAL_MINUTES = 5
SUMMARY_INTERVAL = 15
STRIKE_WINDOW = 300
NEAR_SR_THRESHOLD = 50
RETRY_WAIT = 30  # seconds to wait after file/NSE error

def read_sr_levels(sr_file=SR_FILE):
    supports, resistances = [], []
    with open(sr_file, "r") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.upper().startswith("SUPPORT"):
                supports.append(float(line.split(":")[1]))
            elif line.upper().startswith("RESISTANCE"):
                resistances.append(float(line.split(":")[1]))
    return sorted(supports), sorted(resistances)

def fetch_nifty_chain():
    url = "https://www.nseindia.com/api/option-chain-indices?symbol=NIFTY"
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "referer": "https://www.nseindia.com/option-chain"
    }
    try:
        with requests.Session() as session:
            session.get("https://www.nseindia.com", headers=headers, timeout=10)
            r = session.get(url, headers=headers, timeout=10)
            if r.status_code != 200 or not r.text.strip().startswith('{'):
                raise Exception(f"NSE response error or block: {r.status_code}")
            data = r.json()
            spot = data['records']['underlyingValue']
            expiry = data['records']['expiryDates'][0]
            chain = data['records']['data']
            return spot, expiry, chain
    except Exception as e:
        raise Exception(f"NSE option chain error: {e}")

def get_next_strike(level, strikes, is_resistance=True):
    strikes = sorted(strikes)
    if is_resistance:
        for s in strikes:
            if s > level:
                return s
        return strikes[-1]
    else:
        for s in reversed(strikes):
            if s < level:
                return s
        return strikes[0]

def parse_chain(chain, expiry):
    parsed = {}
    for row in chain:
        if row.get("expiryDate") != expiry:
            continue
        strike = row['strikePrice']
        parsed[strike] = {}
        for side in ["CE", "PE"]:
            d = row.get(side, {})
            if d:
                parsed[strike][side] = {
                    "LTP": d.get("lastPrice", 0),
                    "OI": d.get("openInterest", 0),
                    "OIChg": d.get("changeinOpenInterest", 0),
                    "IV": d.get("impliedVolatility", 0)
                }
    return parsed

def save_oi_snapshot(spot, expiry, parsed, csv_file=CSV_FILE):
    dt = datetime.now().strftime("%Y-%m-%d %H:%M")  # always saves as "YYYY-MM-DD HH:MM"
    rows = []
    for strike, sides in parsed.items():
        for side, vals in sides.items():
            row = {
                "datetime": dt,
                "expiry": expiry,
                "spot": spot,
                "strike": strike,
                "side": side,
                "LTP": vals.get("LTP", 0),
                "OI": vals.get("OI", 0),
                "OIChg": vals.get("OIChg", 0),
                "IV": vals.get("IV", 0)
            }
            rows.append(row)
    df = pd.DataFrame(rows)
    for _ in range(3):  # Try 3 times in case file is locked by Excel
        try:
            if os.path.exists(csv_file):
                df.to_csv(csv_file, mode="a", header=False, index=False)
            else:
                df.to_csv(csv_file, mode="w", header=True, index=False)
            return
        except PermissionError:
            print(f"Permission denied: '{csv_file}'. Is it open in Excel? Retrying in {RETRY_WAIT}s...")
            time.sleep(RETRY_WAIT)
    raise PermissionError(f"Could not write to '{csv_file}' after several tries. Please close it in Excel.")

def load_oi_snapshot(minutes_ago, csv_file=CSV_FILE):
    if not os.path.exists(csv_file):
        return pd.DataFrame()
    df = pd.read_csv(csv_file)
    try:
        df['datetime'] = pd.to_datetime(df['datetime'], format="%Y-%m-%d %H:%M")
    except Exception:
        df['datetime'] = pd.to_datetime(df['datetime'], errors='coerce')  # fallback for rare T in file
    target_time = (datetime.now() - timedelta(minutes=minutes_ago))
    df['diff'] = abs(df['datetime'] - target_time)
    min_diff = df['diff'].min()
    return df[df['diff'] == min_diff].copy()

def send_telegram(message):
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message, "parse_mode": "HTML"}
    try:
        requests.post(url, data=payload, timeout=10)
    except Exception as e:
        print("Telegram send error:", e)

def desk_analysis(now, prev):
    results = {}
    for side in ["CE", "PE"]:
        now_ = now.get(side, {})
        prev_ = prev.get(side, {})
        OI_now = now_.get("OI", 0)
        OI_prev = prev_.get("OI", 0)
        IV_now = now_.get("IV", 0)
        IV_prev = prev_.get("IV", 0)
        LTP_now = now_.get("LTP", 0)
        LTP_prev = prev_.get("LTP", 0)
        delta_OI = OI_now - OI_prev
        pct_OI = 100 * (delta_OI / OI_prev) if OI_prev else 0
        delta_IV = IV_now - IV_prev
        delta_LTP = LTP_now - LTP_prev
        results[side] = {
            "OI_now": OI_now,
            "OI_prev": OI_prev,
            "delta_OI": delta_OI,
            "pct_OI": pct_OI,
            "IV_now": IV_now,
            "IV_prev": IV_prev,
            "delta_IV": delta_IV,
            "LTP_now": LTP_now,
            "LTP_prev": LTP_prev,
            "delta_LTP": delta_LTP
        }
    view = ""
    if results["CE"]["delta_OI"] > 0 and results["CE"]["delta_IV"] < 0:
        view += "• Institutions aggressively writing Calls (CE OI ↑, IV ↓): likely bull trap above resistance.\n"
    if results["PE"]["delta_OI"] > 0 and results["PE"]["delta_IV"] < 0:
        view += "• Institutions writing Puts (PE OI ↑, IV ↓): likely bear trap at support.\n"
    if results["CE"]["delta_OI"] > 0 and results["CE"]["delta_IV"] > 0:
        view += "• Both CE OI and IV rising: institutional buying or strong upside breakout possible.\n"
    if results["PE"]["delta_OI"] > 0 and results["PE"]["delta_IV"] > 0:
        view += "• Both PE OI and IV rising: institutional buying of puts, downside momentum risk.\n"
    return results, view.strip()

def format_alert(spot, level, strike, now, prev, expiry, desk_view, sr_type):
    lines = []
    emoji = "🔺" if sr_type == "RESISTANCE" else "🔻"
    lines.append(f"{emoji} <b>NIFTY Spot {spot:.2f} has reached your {sr_type}: {level:.2f}</b>")
    lines.append(f"Next {'higher' if sr_type=='RESISTANCE' else 'lower'} strike analyzed: <b>{strike}</b> (Expiry: {expiry})")
    lines.append(" — Last 15-Minute Change —")
    for side, name in zip(["CE", "PE"], ["Calls (CE)", "Puts (PE)"]):
        d = now.get(side, {})
        p = prev.get(side, {})
        lines.append(f"<u>{name}</u> @ {strike}:")
        lines.append(
            f"    OI: {d.get('OI',0)} (Δ {d.get('OI',0)-p.get('OI',0)}) | OI Chg: {d.get('OIChg',0)}"
            f"\n    LTP: {d.get('LTP',0):.2f} (Δ {d.get('LTP',0)-p.get('LTP',0):+.2f}) | IV: {d.get('IV',0):.2f} (Δ {d.get('IV',0)-p.get('IV',0):+.2f})"
        )
    lines.append("\n<b>Institutional Analysis:</b>")
    lines.append(desk_view if desk_view else "No significant institutional move detected.")
    return "\n".join(lines)

def format_summary(spot, expiry, parsed, prev_parsed, strikes, nowtime, supports, resistances):
    lines = [f"⏰ <b>{SUMMARY_INTERVAL}-min NIFTY Summary ({nowtime})</b>",
             f"Spot: <b>{spot}</b> | Expiry: {expiry}\n"]
    for sr in supports:
        dist = abs(spot - sr)
        if dist < NEAR_SR_THRESHOLD:
            lines.append(f"⚠️ Spot is near Support: <b>{sr}</b> (distance: {int(dist)})")
    for sr in resistances:
        dist = abs(spot - sr)
        if dist < NEAR_SR_THRESHOLD:
            lines.append(f"⚠️ Spot is near Resistance: <b>{sr}</b> (distance: {int(dist)})")
    lines.append(f"\nStrikes within ±{STRIKE_WINDOW}:")
    for strike in strikes:
        now = parsed.get(strike, {})
        prev = prev_parsed.get(strike, {})
        ce = now.get("CE", {})
        pe = now.get("PE", {})
        ce_prev = prev.get("CE", {})
        pe_prev = prev.get("PE", {})
        lines.append(f"[{strike}]")
        lines.append(f"  CE: OI={ce.get('OI',0)} (Δ {ce.get('OI',0)-ce_prev.get('OI',0,0)}) | LTP={ce.get('LTP',0):.2f} | IV={ce.get('IV',0):.2f}")
        lines.append(f"  PE: OI={pe.get('OI',0)} (Δ {pe.get('OI',0)-pe_prev.get('OI',0,0)}) | LTP={pe.get('LTP',0):.2f} | IV={pe.get('IV',0):.2f}")
    all_ce = [parsed[s].get("CE",{}).get("OI",0) for s in strikes]
    all_pe = [parsed[s].get("PE",{}).get("OI",0) for s in strikes]
    ce_oi_sum = sum(all_ce)
    pe_oi_sum = sum(all_pe)
    if ce_oi_sum > pe_oi_sum * 1.1:
        bias = "Bullish bias (more CE OI near spot)"
    elif pe_oi_sum > ce_oi_sum * 1.1:
        bias = "Bearish bias (more PE OI near spot)"
    else:
        bias = "Neutral (balanced OI)"
    lines.append(f"\nInstitutional Desk: {bias}")
    return "\n".join(lines)

# --- EOD Narrative Logic ---
def get_first_snapshot(csv_file, level, expiry):
    if not os.path.exists(csv_file):
        return None
    df = pd.read_csv(csv_file)
    df = df[(df['expiry']==expiry) & (df['strike']==level)]
    if df.empty:
        return None
    return df[df['datetime']==df['datetime'].min()].iloc[0].to_dict()

def get_prev_close(csv_file, expiry):
    if not os.path.exists(csv_file):
        return None
    df = pd.read_csv(csv_file)
    df = df[df['expiry']==expiry]
    if df.empty:
        return None
    return df['spot'].iloc[0]

def send_eod_alert(spot, expiry, supports, resistances, csv_file=CSV_FILE):
    open_row = None
    for sr in resistances + supports:
        open_row = get_first_snapshot(csv_file, sr, expiry)
        if open_row: break
    open_spot = open_row['spot'] if open_row else spot
    prev_close = get_prev_close(csv_file, expiry) or open_spot
    gap = open_spot - prev_close
    open_bias = []
    for sr in resistances + supports:
        snap = get_first_snapshot(csv_file, sr, expiry)
        if snap:
            bias = f"{'R' if sr in resistances else 'S'} {sr}: CE OI={snap['OI']}, IV={snap['IV']}, LTP={snap['LTP']}"
            open_bias.append(bias)
    open_bias_str = "\n".join(open_bias) if open_bias else "(No data)"
    df = pd.read_csv(csv_file)
    df = df[df['expiry']==expiry]
    trap_str = ""
    trap_row = None
    for sr in resistances + supports:
        mask = (abs(df['spot']-sr)<0.5) & (df['strike']==sr)
        sr_df = df[mask]
        if not sr_df.empty:
            first = sr_df.iloc[0]
            t_str = first['datetime'].split()[1]
            trap_str = (f"• At {t_str}, spot touched {'Resistance' if sr in resistances else 'Support'} ({sr}):\n"
                        f"    CE OI: {first['OI']} | IV: {first['IV']} | LTP: {first['LTP']}")
            trap_row = first
            break
    trap_narrative = ""
    if trap_row is not None:
        trap_time = trap_row['datetime']
        try:
            trap_time_dt = datetime.strptime(trap_time, "%Y-%m-%d %H:%M")
            prev_time = (trap_time_dt - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M")
            prev_row = df[df['datetime']==prev_time]
            if not prev_row.empty:
                prev = prev_row.iloc[0]
                ce_oi_delta = int(trap_row['OI'] - prev['OI'])
                iv_delta = float(trap_row['IV'] - prev['IV'])
                trap_narrative = (f"    (in 15min: CE OI Δ: {ce_oi_delta:+} | IV Δ: {iv_delta:+.2f})")
        except Exception:
            pass
    close_row = df[df['datetime']==df['datetime'].max()].iloc[0] if not df.empty else None
    close_str = ""
    if close_row is not None:
        close_str = (f"Market closed at {close_row['spot']} | "
                     f"CE OI at key strike: {close_row['OI']} | "
                     f"IV: {close_row['IV']} | LTP: {close_row['LTP']}")
    summary = ""
    if trap_row is not None and trap_narrative:
        if 'iv_delta' in locals() and iv_delta < 0 and ce_oi_delta > 0:
            summary = ("Institutions aggressively wrote calls at resistance, OI surged and IV dropped: "
                       "classic bull trap. Retailers who bought the breakout were trapped as price reversed.")
        elif 'iv_delta' in locals() and iv_delta > 0 and ce_oi_delta > 0:
            summary = ("Institutions bought calls with IV rising: possible breakout, but watch for follow-through.")
        else:
            summary = "Institutional action unclear from OI/IV pattern."
    else:
        summary = "No significant trap detected today."
    gap_str = ("Gap up" if gap > 0 else "Gap down" if gap < 0 else "Flat") + f" ({gap:+.0f})"
    msg = (f"🌇 <b>NIFTY End-of-Day Institutional Recap</b>\n\n"
           f"• Open: {open_spot} ({gap_str} from prev close {prev_close})\n"
           f"• Opening bias:\n{open_bias_str}\n"
           f"{trap_str}\n{trap_narrative}\n"
           f"{summary}\n"
           f"{close_str}")
    send_telegram(msg)

def send_start_of_day_alert(spot, expiry, supports, resistances):
    msg = (f"🌅 Good morning! NIFTY market is open.\n\n"
           f"Spot: {spot} | Expiry: {expiry}\n"
           f"Today's Resistances: {', '.join(map(str,resistances))}\n"
           f"Today's Supports: {', '.join(map(str,supports))}\n"
           f"Ready for institutional desk analysis—have a profitable day!")
    send_telegram(msg)

def main_loop():
    print("=== Starting Nifty Institutional Alert Bot ===")
    last_summary_time = None
    sent_start = False
    sent_eod = False
    while True:
        try:
            supports, resistances = read_sr_levels()
            try:
                spot, expiry, chain = fetch_nifty_chain()
            except Exception as e:
                send_telegram(f"Error in institutional alert script: {e}")
                print(e)
                time.sleep(RETRY_WAIT)
                continue
            all_strikes = sorted(set(row['strikePrice'] for row in chain if row.get("expiryDate") == expiry))
            parsed = parse_chain(chain, expiry)
            try:
                save_oi_snapshot(spot, expiry, parsed)
            except PermissionError as e:
                send_telegram(f"Error in institutional alert script: {e}")
                print(e)
                time.sleep(RETRY_WAIT)
                continue
            prev_snap = load_oi_snapshot(15)
            nowtime = datetime.now().strftime("%H:%M")
            # --- Start-of-day Alert ---
            if nowtime == "09:15" and not sent_start:
                send_start_of_day_alert(spot, expiry, supports, resistances)
                sent_start = True
            # --- S/R Alerts ---
            if not prev_snap.empty:
                for level in resistances:
                    if abs(spot - level) < 0.5:
                        strike = get_next_strike(level, all_strikes, is_resistance=True)
                        now = parsed.get(strike, {})
                        prev_row = prev_snap[(prev_snap['strike']==strike) & (prev_snap['side'].isin(['CE','PE']))]
                        prev = {
                            "CE": prev_row[prev_row['side']=="CE"].iloc[0].to_dict() if not prev_row[prev_row['side']=="CE"].empty else {},
                            "PE": prev_row[prev_row['side']=="PE"].iloc[0].to_dict() if not prev_row[prev_row['side']=="PE"].empty else {},
                        }
                        results, view = desk_analysis(now, prev)
                        msg = format_alert(spot, level, strike, now, prev, expiry, view, "RESISTANCE")
                        send_telegram(msg)
                for level in supports:
                    if abs(spot - level) < 0.5:
                        strike = get_next_strike(level, all_strikes, is_resistance=False)
                        now = parsed.get(strike, {})
                        prev_row = prev_snap[(prev_snap['strike']==strike) & (prev_snap['side'].isin(['CE','PE']))]
                        prev = {
                            "CE": prev_row[prev_row['side']=="CE"].iloc[0].to_dict() if not prev_row[prev_row['side']=="CE"].empty else {},
                            "PE": prev_row[prev_row['side']=="PE"].iloc[0].to_dict() if not prev_row[prev_row['side']=="PE"].empty else {},
                        }
                        results, view = desk_analysis(now, prev)
                        msg = format_alert(spot, level, strike, now, prev, expiry, view, "SUPPORT")
                        send_telegram(msg)
            # --- 15-min Summary ---
            if last_summary_time is None or (datetime.now() - last_summary_time).seconds // 60 >= SUMMARY_INTERVAL:
                summary_strikes = [s for s in all_strikes if abs(s-spot)<=STRIKE_WINDOW]
                prev15 = load_oi_snapshot(15)
                prev_parsed = {}
                for strike in summary_strikes:
                    prev_row = prev15[(prev15['strike']==strike) & (prev15['side'].isin(['CE','PE']))]
                    prev_parsed[strike] = {
                        "CE": prev_row[prev_row['side']=="CE"].iloc[0].to_dict() if not prev_row[prev_row['side']=="CE"].empty else {},
                        "PE": prev_row[prev_row['side']=="PE"].iloc[0].to_dict() if not prev_row[prev_row['side']=="PE"].empty else {},
                    }
                msg = format_summary(spot, expiry, parsed, prev_parsed, summary_strikes, nowtime, supports, resistances)
                send_telegram(msg)
                last_summary_time = datetime.now()
            # --- EOD Alert at 3:30 PM ---
            if nowtime == "15:30" and not sent_eod:
                send_eod_alert(spot, expiry, supports, resistances)
                sent_eod = True
            if nowtime != "15:30":
                sent_eod = False
            if nowtime != "09:15":
                sent_start = False
            print(f"{datetime.now()}: Ran analysis for spot {spot}.")
        except Exception as e:
            print(f"Error: {e}")
            send_telegram(f"Error in institutional alert script: {e}")
        time.sleep(INTERVAL_MINUTES * 60)

if __name__ == "__main__":
    main_loop()
