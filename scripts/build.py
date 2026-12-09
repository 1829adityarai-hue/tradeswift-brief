#!/usr/bin/env python3
"""Tradeswift Opening Bell - daily data builder.

Fetches ONLY official exchange / regulator publications, computes the poster
sections, and writes data.enc.json (AES-256-GCM, key = PBKDF2(SITE_PASSWORD)).

Sources
  NSE archives (nsearchives.nseindia.com)
    - F&O UDiFF bhavcopy  -> OI buildup (ranked by OI % change, not absolute OI)
    - CM  UDiFF bhavcopy  -> unusual volume, 30 DSMA, previous-week high/low
    - index close file    -> Nifty / Bank Nifty pivots, India VIX
    - F&O ban list        -> securities in ban period
  NSE IX (nseix.com)      -> GIFT Nifty near-month future
  BSE (bseindia.com)      -> Sensex (pivots)
  Nasdaq (nasdaq.com)     -> NASDAQ Composite
  Federal Reserve         -> FOMC meeting dates
  U.S. EIA (eia.gov)      -> Brent / WTI spot (needs free EIA_API_KEY secret)
  events.json in repo     -> India / UK / US releases you add from MOSPI, RBI, ONS, BLS calendars

Anything that cannot be fetched from its official source is left empty ("—")
and listed under warnings. No aggregators, no scraping behind bot walls.
"""
from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
HIST_FILE = ROOT / "data" / "history.json"
EVENTS_FILE = ROOT / "events.json"
OUT_FILE = ROOT / "data.enc.json"
IST = ZoneInfo("Asia/Kolkata")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
HIST_DAYS = 45          # sessions kept for 30 DSMA / 20-day average volume
AVG_VOL_DAYS = 20
DSMA = 30
TOP = 3

warnings: list[str] = []
sources: list[dict] = []


def warn(msg: str) -> None:
    print("WARN:", msg, file=sys.stderr)
    warnings.append(msg)


def used(name: str, url: str) -> None:
    sources.append({"name": name, "url": url})


# ---------------------------------------------------------------- http
def get(url: str, referer: str | None = None, accept: str = "*/*", tries: int = 3) -> bytes | None:
    hdr = {"User-Agent": UA, "Accept": accept, "Accept-Language": "en-US,en;q=0.9"}
    if referer:
        hdr["Referer"] = referer
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=40) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            print(f"  HTTP {e.code} {url}", file=sys.stderr)
        except Exception as e:  # network hiccup
            print(f"  {type(e).__name__} {url}: {e}", file=sys.stderr)
        time.sleep(2 * (i + 1))
    return None


def nse(path: str) -> bytes | None:
    return get("https://nsearchives.nseindia.com" + path, referer="https://www.nseindia.com/")


def unzip_csv(blob: bytes) -> list[dict]:
    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        name = z.namelist()[0]
        text = z.read(name).decode("utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


def f(x) -> float:
    try:
        return float(str(x).strip().replace(",", ""))
    except ValueError:
        return 0.0


# ---------------------------------------------------------------- NSE files
def fo_bhav(d: dt.date):
    b = nse(f"/content/fo/BhavCopy_NSE_FO_0_0_0_{d:%Y%m%d}_F_0000.csv.zip")
    return unzip_csv(b) if b else None


def cm_bhav(d: dt.date):
    b = nse(f"/content/cm/BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv.zip")
    return unzip_csv(b) if b else None


def index_close(d: dt.date):
    b = nse(f"/content/indices/ind_close_all_{d:%d%m%Y}.csv")
    if not b:
        return None
    return {r["Index Name"].strip(): r for r in csv.DictReader(io.StringIO(b.decode("utf-8-sig")))}


def ban_list(d: dt.date):
    b = nse(f"/archives/fo/sec_ban/fo_secban_{d:%d%m%Y}.csv")
    if b is None:
        return None
    out = []
    for line in b.decode("utf-8-sig").splitlines()[1:]:
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2 and parts[1]:
            out.append(parts[1])
    return out


def last_session(today: dt.date) -> tuple[dt.date, list[dict]]:
    """Most recent trading day before `today` whose F&O bhavcopy is published."""
    d = today - dt.timedelta(days=1)
    for _ in range(10):
        if d.weekday() < 5:
            rows = fo_bhav(d)
            if rows:
                return d, rows
        d -= dt.timedelta(days=1)
    raise SystemExit("No NSE F&O bhavcopy found in the last 10 days")


# ---------------------------------------------------------------- history (F&O stocks only)
def load_hist() -> dict:
    try:
        return json.loads(HIST_FILE.read_text())
    except Exception:
        return {}


def cm_rows_for(rows: list[dict], universe: set[str]) -> dict:
    """{SYM: [open, high, low, close, prev_close, volume]} for EQ series."""
    out = {}
    for r in rows:
        if r["TckrSymb"] in universe and r["SctySrs"] == "EQ":
            out[r["TckrSymb"]] = [f(r["OpnPric"]), f(r["HghPric"]), f(r["LwPric"]),
                                  f(r["ClsPric"]), f(r["PrvsClsgPric"]), int(f(r["TtlTradgVol"]))]
    return out


def update_hist(hist: dict, sess: dt.date, universe: set[str]) -> dict:
    """Ensure history holds the last HIST_DAYS sessions up to `sess` (backfills on first run)."""
    want, d = [], sess
    while len(want) < HIST_DAYS and (sess - d).days < 90:
        if d.weekday() < 5:
            want.append(d)
        d -= dt.timedelta(days=1)
    for d in sorted(want):
        k = d.isoformat()
        if k in hist:
            continue
        rows = cm_bhav(d)
        if rows:
            hist[k] = cm_rows_for(rows, universe)
            print("  history +", k)
        time.sleep(0.4)
    keep = sorted(hist)[-HIST_DAYS:]
    return {k: hist[k] for k in keep}


def adjusted_series(hist: dict, sym: str):
    """Chronological [(date, o,h,l,c,vol)] adjusted backwards for splits/bonus using
    each session's official previous close (PrvsClsgPric is ex-adjusted by NSE)."""
    days = [k for k in sorted(hist) if sym in hist[k]]
    if not days:
        return []
    series = [[k] + list(hist[k][sym]) for k in days]  # k,o,h,l,c,pc,v
    factor = 1.0
    out = []
    for i in range(len(series) - 1, -1, -1):
        k, o, h, l, c, pc, v = series[i]
        out.append((k, o * factor, h * factor, l * factor, c * factor, v / factor if factor else v))
        if i > 0:
            prev_c = series[i - 1][4]
            if prev_c > 0 and pc > 0 and abs(pc / prev_c - 1) > 0.02:
                factor *= pc / prev_c  # corporate action between the two sessions
    return out[::-1]


# ---------------------------------------------------------------- sections
def oi_buildup(fo: list[dict]) -> dict:
    """Stock futures, all expiries combined (roll-over neutral).
    OI% = sum(ChngInOpnIntrst) / sum(prior OI) * 100. Ranked by OI% - never by absolute OI."""
    agg = defaultdict(lambda: {"oi": 0.0, "chg": 0.0, "near": None})
    for r in fo:
        if r["FinInstrmTp"] != "STF":
            continue
        a = agg[r["TckrSymb"]]
        a["oi"] += f(r["OpnIntrst"])
        a["chg"] += f(r["ChngInOpnIntrst"])
        exp = r["XpryDt"]
        if a["near"] is None or exp < a["near"]["XpryDt"]:
            a["near"] = r
    rows = []
    for sym, a in agg.items():
        prior = a["oi"] - a["chg"]
        n = a["near"]
        pc, c = f(n["PrvsClsgPric"]), f(n["ClsPric"])
        if prior <= 0 or pc <= 0 or c <= 0:
            continue
        rows.append({"sym": sym, "pct": round(a["chg"] / prior * 100, 2), "px": (c / pc - 1) * 100})
    lb = sorted([r for r in rows if r["px"] > 0 and r["pct"] > 0], key=lambda r: -r["pct"])
    sb = sorted([r for r in rows if r["px"] < 0 and r["pct"] > 0], key=lambda r: -r["pct"])
    sc = sorted([r for r in rows if r["px"] > 0 and r["pct"] < 0], key=lambda r: r["pct"])
    lu = sorted([r for r in rows if r["px"] < 0 and r["pct"] < 0], key=lambda r: r["pct"])
    strip = lambda L: [{"sym": r["sym"], "pct": r["pct"]} for r in L[:TOP]]
    return {"long_buildup": strip(lb), "short_buildup": strip(sb),
            "short_covering": strip(sc), "long_unwinding": strip(lu)}


def stock_sections(hist: dict, sess: dt.date, universe: set[str]):
    k = sess.isoformat()
    sessions = sorted(hist)
    rising, falling, d_above, d_below, w_above, w_below = [], [], [], [], [], []
    # previous calendar week (Mon-Fri before the week of `sess`)
    wk_start = sess - dt.timedelta(days=sess.weekday())
    pw_start, pw_end = wk_start - dt.timedelta(days=7), wk_start - dt.timedelta(days=1)
    for sym in universe:
        s = adjusted_series(hist, sym)
        if not s or s[-1][0] != k:
            continue
        _, o, h, l, c, v = s[-1]
        prev = s[-2] if len(s) > 1 else None
        # unusual volume vs 20-session average (excluding today)
        past = s[-1 - AVG_VOL_DAYS:-1]
        if prev and len(past) >= 10:
            avg = sum(x[5] for x in past) / len(past)
            if avg > 0:
                item = {"sym": sym, "vol": int(round(v)), "avg": int(round(avg)), "r": v / avg}
                (rising if c > prev[4] else falling if c < prev[4] else []).append(item)
        # fresh cross of the 30-day simple moving average of closes
        if len(s) >= DSMA + 1:
            sma = sum(x[4] for x in s[-DSMA:]) / DSMA
            sma_y = sum(x[4] for x in s[-DSMA - 1:-1]) / DSMA
            if c > sma and prev[4] <= sma_y:
                d_above.append((sym, c / sma - 1))
            elif c < sma and prev[4] >= sma_y:
                d_below.append((sym, c / sma - 1))
        # previous week high / low breach
        pw = [x for x in s if pw_start.isoformat() <= x[0] <= pw_end.isoformat()]
        if pw:
            ph, pl = max(x[2] for x in pw), min(x[3] for x in pw)
            if c > ph:
                w_above.append((sym, c / ph - 1))
            elif c < pl:
                w_below.append((sym, c / pl - 1))
    pick = lambda L, rev: [x[0] for x in sorted(L, key=lambda x: x[1], reverse=rev)[:TOP]]
    by_r = lambda L: [{k2: x[k2] for k2 in ("sym", "vol", "avg")} for x in sorted(L, key=lambda x: -x["r"])[:TOP]]
    if len(sessions) < DSMA + 1:
        warn(f"Only {len(sessions)} sessions of history - 30 DSMA needs {DSMA + 1}")
    return ({"rising": by_r(rising), "falling": by_r(falling)},
            {"above": pick(d_above, True), "below": pick(d_below, False)},
            {"above": pick(w_above, True), "below": pick(w_below, False)})


def breadth(cm_today: dict) -> float | None:
    adv = sum(1 for v in cm_today.values() if v[3] > v[4] > 0)
    dec = sum(1 for v in cm_today.values() if 0 < v[3] < v[4])
    return adv / (adv + dec) * 100 if adv + dec else None


# ---------------------------------------------------------------- pivots & bullets
def r5(x: float) -> int:
    return int(5 * round(x / 5))


def pivots(h: float, l: float, c: float) -> dict:
    p = (h + l + c) / 3
    return {"s1": r5(2 * p - h), "s2": r5(p - (h - l)), "s3": r5(l - 2 * (h - p)),
            "r1": r5(2 * p - l), "r2": r5(p + (h - l))}


def level_bullet(name: str, pv: dict, lead: str) -> str:
    return (f"{name} {lead} {pv['s1']}-{pv['s2']} and resistance {'levels ' if name == 'Nifty' else 'at '}"
            f"{pv['r1']}-{pv['r2']}. Bearish mood will activate only below {pv['s2']} and "
            f"{'it ' if name == 'Nifty' else ''}can accelerate towards {pv['s3']} marks.")


# ---------------------------------------------------------------- other official sources
def find_num(obj, keys):
    """Search nested JSON for the first numeric value under any of `keys` (case-insensitive)."""
    if isinstance(obj, dict):
        for kk, vv in obj.items():
            if kk.lower() in keys and f(vv):
                return f(vv)
        for vv in obj.values():
            r = find_num(vv, keys)
            if r:
                return r
    elif isinstance(obj, list):
        for vv in obj:
            r = find_num(vv, keys)
            if r:
                return r
    return None


def gift_nifty():
    url = "https://www.nseix.com/api/market-rate?type=derivatives"
    b = get(url, referer="https://www.nseix.com/", accept="application/json, text/plain, */*")
    if not b:
        return None
    try:
        data = json.loads(b)
    except ValueError:
        return None
    best = None

    def walk(o):
        nonlocal best
        if isinstance(o, dict):
            vals = {str(v).upper() for v in o.values() if isinstance(v, str)}
            if "NIFTY" in vals and any("FUT" in v for v in vals | {str(k).upper() for k in o}):
                px = find_num(o, {"ltp", "lastprice", "last_price", "lasttradedprice", "ltpprice"})
                exp = next((v for k, v in o.items() if "expir" in k.lower()), "")
                if px and (best is None or str(exp) < str(best[1])):
                    best = (px, exp)
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)

    walk(data)
    if best:
        used("NSE IX - GIFT Nifty near-month future", "https://www.nseix.com/")
        return best[0]
    return None


def bse_sensex():
    """Previous session Sensex H/L/C from BSE's own site."""
    url = "https://api.bseindia.com/BseIndiaAPI/api/GetSensexData/w"
    b = get(url, referer="https://www.bseindia.com/", accept="application/json, text/plain, */*", tries=2)
    if not b:
        return None
    try:
        j = json.loads(b)
        row = j[0] if isinstance(j, list) else j
        h, l, c = (find_num(row, {k}) for k in ("high", "low", "ltp"))
        if h and l and c:
            used("BSE - S&P BSE Sensex", "https://www.bseindia.com/")
            return h, l, c
    except Exception:
        pass
    return None


def nasdaq_quote(sym: str):
    url = f"https://api.nasdaq.com/api/quote/{sym}/info?assetclass=index"
    b = get(url, referer="https://www.nasdaq.com/", accept="application/json, text/plain, */*")
    try:
        p = json.loads(b)["data"]["primaryData"]
        price, chg = f(p["lastSalePrice"]), f(p["netChange"])
        date = dt.datetime.strptime(p["lastTradeTimestamp"].split(" ET")[0].strip()[:12].strip(), "%b %d, %Y").date()
        used("Nasdaq - NASDAQ Composite", "https://www.nasdaq.com/market-activity/index/comp")
        return {"price": price, "chg": chg, "date": date.isoformat()}
    except Exception:
        return None


def eia_spot(series: str):
    key = os.environ.get("EIA_API_KEY", "").strip()
    if not key:
        return None
    url = ("https://api.eia.gov/v2/petroleum/pri/spt/data/?frequency=daily&data[0]=value"
           f"&facets[series][]={series}&sort[0][column]=period&sort[0][direction]=desc&length=1&api_key={key}")
    b = get(url.replace("[", "%5B").replace("]", "%5D"))
    try:
        r = json.loads(b)["response"]["data"][0]
        used(f"U.S. EIA - {series} spot", "https://www.eia.gov/petroleum/")
        return {"price": f(r["value"]), "date": r["period"]}
    except Exception:
        return None


MONTHS = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                       "August", "September", "October", "November", "December"], 1)}


def fomc_dates() -> list[dt.date]:
    url = "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm"
    b = get(url)
    if not b:
        return []
    html = b.decode("utf-8", "replace")
    out = []
    parts = re.split(r'<h4><a id="\d+">(\d{4}) FOMC Meetings', html)
    for i in range(1, len(parts) - 1, 2):
        year, body = int(parts[i]), parts[i + 1]
        for mon, days in re.findall(r'fomc-meeting__month[^>]*><strong>([A-Za-z/]+)</strong>.*?'
                                    r'fomc-meeting__date[^>]*>([0-9\-]+)', body, re.S):
            mon = mon.split("/")[-1]
            last = days.split("-")[-1]
            if mon in MONTHS and last.isdigit():
                try:
                    out.append(dt.date(year, MONTHS[mon], int(last)))
                except ValueError:
                    pass
    if out:
        used("Federal Reserve - FOMC calendar", url)
    return out


def events(poster: dt.date) -> dict:
    horizon = poster + dt.timedelta(days=7)
    ev = {"India": [], "UK": [], "US": []}
    try:
        manual = json.loads(EVENTS_FILE.read_text())
    except Exception:
        manual = []
    for e in manual:
        try:
            d = dt.date.fromisoformat(e["date"])
        except Exception:
            continue
        if poster <= d <= horizon and e.get("country") in ev:
            ev[e["country"]].append(f"{e['name']} on {d.day} {d:%b}" if d != poster else e["name"])
    for d in fomc_dates():
        if poster <= d <= horizon:
            ev["US"].insert(0, "Fed Interest Rate Decision" + ("" if d == poster else f" on {d.day} {d:%b}"))
    return {k: v[:3] for k, v in ev.items()}


# ---------------------------------------------------------------- encryption
def encrypt(payload: dict, password: str) -> dict:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    salt, iv, it = os.urandom(16), os.urandom(12), 250_000
    key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=it).derive(password.encode())
    ct = AESGCM(key).encrypt(iv, json.dumps(payload, separators=(",", ":")).encode(), None)
    e = lambda x: base64.b64encode(x).decode()
    return {"v": 1, "iter": it, "salt": e(salt), "iv": e(iv), "ct": e(ct),
            "generated_at": payload["data"]["generated_at"]}


# ---------------------------------------------------------------- main
def main() -> None:
    now = dt.datetime.now(IST)
    poster = dt.date.fromisoformat(os.environ["POSTER_DATE"]) if os.environ.get("POSTER_DATE") else now.date()
    print("Poster date", poster)

    sess, fo = last_session(poster)
    used("NSE - F&O UDiFF bhavcopy " + sess.isoformat(), "https://www.nseindia.com/all-reports-derivatives")
    universe = {r["TckrSymb"] for r in fo if r["FinInstrmTp"] == "STF"}
    print("Last session", sess, "| F&O stocks", len(universe))

    hist = update_hist(load_hist(), sess, universe)
    HIST_FILE.parent.mkdir(exist_ok=True)
    HIST_FILE.write_text(json.dumps(hist, separators=(",", ":")))
    if sess.isoformat() not in hist:
        raise SystemExit("CM bhavcopy for last session missing")
    used("NSE - CM UDiFF bhavcopy (45 sessions)", "https://www.nseindia.com/all-reports")

    unusual, dsma, week = stock_sections(hist, sess, universe)
    oi = oi_buildup(fo)

    # ---- index levels
    bullets = []
    ix = index_close(sess)
    nifty = bank = vix = None
    if ix:
        used("NSE - index closing values " + sess.isoformat(), "https://www.nseindia.com/reports-indices-historical-index-data")
        g = lambda n: ix.get(n)
        nifty, bank, vix = g("Nifty 50"), g("Nifty Bank"), g("India VIX")
    else:
        warn("NSE index close file not published")

    gift = gift_nifty()
    if nifty and gift:
        diff = round(gift - f(nifty["Closing Index Value"]))
        mood = "gap up" if diff > 30 else "gap down" if diff < -30 else "open flat"
        verb = "open " + mood if mood != "open flat" else mood
        bullets.append(f"Benchmark Index Nifty expected to {verb} as GIFT Nifty trading at {round(gift)} "
                       f"({diff:+d} pts) in early morning around ({now:%I:%M %p}).".replace("(+", "("))
    else:
        warn("GIFT Nifty not available from NSE IX - opening bullet left for manual edit")
        bullets.append("Benchmark Index Nifty expected to open — as GIFT Nifty trading at — in early morning.")
    if nifty:
        pv = pivots(f(nifty["High Index Value"]), f(nifty["Low Index Value"]), f(nifty["Closing Index Value"]))
        bullets.append(level_bullet("Nifty", pv, "support levels at") + " Market may remain volatile.")
    if bank:
        pv = pivots(f(bank["High Index Value"]), f(bank["Low Index Value"]), f(bank["Closing Index Value"]))
        bullets.append(level_bullet("Bank Nifty", pv, "support"))
    sx = bse_sensex()
    if sx:
        bullets.append(level_bullet("Sensex", pivots(*sx), "support"))
    else:
        warn("Sensex not reachable on BSE's site - Sensex bullet omitted")

    ban = ban_list(poster)
    if ban is not None:
        used("NSE - F&O securities in ban " + poster.isoformat(), "https://www.nseindia.com/reports/fo-ban-securities")
    else:
        warn("F&O ban list for poster date not yet published by NSE")

    world = {"nasdaq": nasdaq_quote("COMP"), "brent": eia_spot("RBRTE"), "wti": eia_spot("RWTC"),
             "dji": None, "ftse": None, "n225": None, "hsi": None}
    if not os.environ.get("EIA_API_KEY"):
        warn("Brent/WTI need the free EIA_API_KEY secret (eia.gov) - left blank")
    warn("DJI, FTSE, NI225, HSI: index owners block automated access - fill via Edit text if needed")

    # ---- sentiment: 60% F&O-stock breadth, 40% India VIX direction
    br = breadth(hist[sess.isoformat()])
    vix_c, vix_chg = (f(vix["Closing Index Value"]), f(vix["Points Change"])) if vix else (None, None)
    vix_pct = f(vix["Change(%)"]) if vix else 0.0
    vix_score = max(0.0, min(100.0, 50 - vix_pct * 5))
    score = round(0.6 * (br if br is not None else 50) + 0.4 * vix_score)
    label = ("EXTREME FEAR" if score < 20 else "FEAR" if score < 40 else "CONSOLIDATION" if score < 60
             else "GREED" if score < 80 else "EXTREME GREED")

    data = {
        "poster_date": poster.isoformat(), "last_session": sess.isoformat(),
        "generated_at": now.isoformat(timespec="seconds"), "asof": now.strftime("%H:%M"),
        "bullets": bullets, "unusual": unusual, "dsma": dsma, "week": week, "oi": oi,
        "fo_ban": ban, "world": world, "events": events(poster),
        "sentiment": {"score": score, "label": label, "vix": vix_c, "vix_chg": vix_chg,
                      "breadth": round(br, 1) if br is not None else None},
        "warnings": warnings, "sources": sources,
    }
    if os.environ.get("DUMP_JSON"):
        Path(os.environ["DUMP_JSON"]).write_text(json.dumps(data, indent=1))
    pw = os.environ.get("SITE_PASSWORD")
    if not pw:
        print("SITE_PASSWORD not set - not writing data.enc.json")
        return
    payload = {"data": data, "repo": os.environ.get("GITHUB_REPOSITORY", ""),
               "ref": os.environ.get("GITHUB_REF_NAME", "main"),
               "dispatch_token": os.environ.get("DISPATCH_TOKEN", "")}
    OUT_FILE.write_text(json.dumps(encrypt(payload, pw)))
    print("Wrote", OUT_FILE.name, "| warnings:", len(warnings))


if __name__ == "__main__":
    main()
