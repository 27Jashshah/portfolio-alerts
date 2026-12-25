#!/usr/bin/env python3
"""Portfolio alerts: pushes to your phone through Pushover.

One run does four things:
  1. Price check. For every holding whose market is open (pre-market and after-hours
     included for US names), compare the latest price with the previous close. A move of
     MOVE_PCT (10%) up or down pushes an alert; it pushes again only at each further
     STEP_PCT (5 points) or if the direction flips. Two one-minute prices in a row must
     agree, so a single bad print cannot fire it.
  2. Outbox. Rows with Status = Pending in the Notion "Alert hub" database (written by
     the hourly Claude news task, or anything else) are pushed and marked Sent.
  3. Reminders: GitHub token expiry, and a warning if the holdings list or the price feed
     has gone stale.
  4. State (what was already alerted today) is kept in the STATE row of the same Notion
     database, so the repository itself holds no data about the portfolio.

Standard library only: nothing to install on the runner.

Usage:  python3 alerts.py [--mode check|dry-run|selftest]
Secrets come from the environment: PUSHOVER_APP_TOKEN, PUSHOVER_USER_KEY, NOTION_TOKEN,
NOTION_DB_ID (and optionally NOTION_DATA_SOURCE_ID, LOG_DETAIL=1).
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
YAHOO = "https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?range=1d&interval=1m&includePrePost=true"
NOTION = "https://api.notion.com/v1"
PUSHOVER = "https://api.pushover.net/1/messages.json"

DEFAULTS = {
    "move_pct": 10.0,           # first alert at this move against the previous close
    "step_pct": 5.0,            # then again at each further step (15%, 20%, ...)
    "confirm_bars": 2,          # one-minute prices in a row that must agree
    "outbox_max_age_hours": 3,  # a Pending row older than this is marked Expired, not sent
    "outbox_max_per_run": 8,
    "holdings_stale_days": 4,   # warn if the HOLDINGS row has not been refreshed for this long
    "feed_fail_runs": 30,       # warn after this many runs in a row with no prices at all
    "link_template": "https://finance.yahoo.com/quote/{symbol}",
    "pat_created": "",          # YYYY-MM-DD the cron-job.org GitHub token was created
    "pat_lifetime_days": 90,
    "pat_warn_days": 7,
}
CCY = {"USD": "$", "GBP": "£", "EUR": "€", "GBp": "", "GBX": ""}


class HttpError(Exception):
    def __init__(self, status, body=""):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status


def http(url, method="GET", headers=None, data=None, timeout=12):
    """One HTTP call. Returns parsed JSON. Raises HttpError on a non-2xx answer."""
    req = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raise HttpError(e.code, e.read().decode("utf-8", "replace")) from None


def log(msg):
    print(msg, flush=True)


def detail(msg):
    """Anything that names a holding. Printed only when LOG_DETAIL=1, so a public
    repository's run logs never show the portfolio."""
    if os.environ.get("LOG_DETAIL") == "1":
        print(msg, flush=True)


def load_config(path=None):
    cfg = dict(DEFAULTS)
    p = Path(path) if path else HERE / "config.json"
    if p.exists():
        cfg.update(json.loads(p.read_text()))
    return cfg


# ---------------------------------------------------------------- markets

def market_open(symbol, now):
    """True while it is worth asking for a price. London listings (.L): 07:50-16:40 London.
    Everything else is treated as US: 04:00-20:05 New York, which covers pre-market and
    after-hours. Weekends are closed; exchange holidays just return no fresh price."""
    if symbol.upper().endswith(".L"):
        t = now.astimezone(ZoneInfo("Europe/London"))
        start, end = (7, 50), (16, 40)
    else:
        t = now.astimezone(ZoneInfo("America/New_York"))
        start, end = (4, 0), (20, 5)
    if t.weekday() >= 5:
        return False
    return start <= (t.hour, t.minute) <= end


# ---------------------------------------------------------------- prices

def parse_quote(symbol, payload, now, confirm_bars=2):
    """Turn Yahoo's chart answer into {symbol, prev, last, pct, pcts, day, phase, currency}.
    Returns None when there is no price from today's session yet."""
    try:
        res = payload["chart"]["result"][0]
        meta = res["meta"]
        closes = res["indicators"]["quote"][0].get("close") or []
        stamps = res.get("timestamp") or []
    except (KeyError, IndexError, TypeError):
        return None
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    if not prev or prev <= 0:
        return None
    bars = [(t, c) for t, c in zip(stamps, closes) if c is not None and c > 0]
    if not bars:
        return None
    tz = ZoneInfo(meta.get("exchangeTimezoneName") or "America/New_York")
    last_t, last = bars[-1]
    day = datetime.fromtimestamp(last_t, tz).date()
    if day != now.astimezone(tz).date():
        return None                      # still yesterday's data: nothing new to judge
    recent = bars[-confirm_bars:]
    reg = (meta.get("currentTradingPeriod") or {}).get("regular") or {}
    phase = "regular"
    if reg.get("start") and last_t < reg["start"]:
        phase = "pre-market"
    elif reg.get("end") and last_t >= reg["end"]:
        phase = "after hours"
    return {
        "symbol": symbol, "prev": float(prev), "last": float(last),
        "pct": (last / prev - 1) * 100,
        "pcts": [(c / prev - 1) * 100 for _, c in recent],
        "bars": len(recent), "day": day.isoformat(), "phase": phase,
        "currency": meta.get("currency") or "",
    }


def fetch_quote(symbol, now, confirm_bars=2):
    """Returns (quote or None, error or None). error is 'rate' on HTTP 429."""
    last_err = "error"
    for host in ("query1", "query2"):
        url = YAHOO.format(host=host, sym=urllib.parse.quote(symbol))
        try:
            return parse_quote(symbol, http(url, headers={"User-Agent": UA, "Accept": "application/json"}), now, confirm_bars), None
        except HttpError as e:
            if e.status == 429:
                return None, "rate"
            if e.status == 404:
                return None, "unknown"
            last_err = f"http {e.status}"
        except Exception as e:           # network trouble, bad JSON
            last_err = type(e).__name__
    return None, last_err


def fetch_quotes(symbols, now, confirm_bars=2):
    with ThreadPoolExecutor(max_workers=6) as pool:
        return list(pool.map(lambda s: fetch_quote(s, now, confirm_bars), symbols))


# ---------------------------------------------------------------- the 10% rule

def move_level(pct, move, step):
    """10.0-14.99 -> 10, 15.0-19.99 -> 15, ... 0 when the move is under the threshold."""
    a = abs(pct)
    if a < move:
        return 0
    return move + step * int((a - move) // step)


def evaluate_move(q, seen, cfg):
    """Decide whether this quote deserves a push. `seen` is the state entry for the symbol:
    [day, direction, level] or None. Returns (alert or None, new_seen)."""
    move, step, need = cfg["move_pct"], cfg["step_pct"], cfg["confirm_bars"]
    if q["bars"] < need:
        return None, seen
    pcts = q["pcts"]
    if not (all(p >= move for p in pcts) or all(p <= -move for p in pcts)):
        return None, seen
    direction = "u" if pcts[-1] > 0 else "d"
    # the level every confirming price has reached, so one spike cannot jump a step
    level = min(move_level(p, move, step) for p in pcts)
    if seen and seen[0] == q["day"] and seen[1] == direction and seen[2] >= level:
        return None, seen
    return {"symbol": q["symbol"], "pct": q["pct"], "last": q["last"], "prev": q["prev"],
            "phase": q["phase"], "currency": q["currency"], "direction": direction,
            "level": level}, [q["day"], direction, level]


def display(symbol):
    s = symbol[:-2] if symbol.upper().endswith(".L") else symbol
    return s.replace("-", " ")


def money(v, ccy):
    if ccy in ("GBp", "GBX"):
        return f"{v:,.2f}p"
    return f"{CCY.get(ccy, '')}{v:,.2f}"


def move_message(a, cfg):
    name = display(a["symbol"])
    title = f"{name} {a['pct']:+.1f}% today"
    where = "" if a["phase"] == "regular" else f" ({a['phase']})"
    body = (f"{name} is {'up' if a['direction'] == 'u' else 'down'} {abs(a['pct']):.1f}% against yesterday's close{where}. "
            f"Now {money(a['last'], a['currency'])}, yesterday {money(a['prev'], a['currency'])}.")
    return {"title": title, "message": body,
            "url": cfg["link_template"].format(symbol=urllib.parse.quote(a["symbol"])),
            "url_title": f"Open {name}", "priority": 0}


# ---------------------------------------------------------------- Pushover

def pushover_send(msg, env):
    form = {"token": env["PUSHOVER_APP_TOKEN"], "user": env["PUSHOVER_USER_KEY"],
            "title": msg["title"][:250], "message": msg["message"][:1024],
            "priority": str(msg.get("priority", 0))}
    if msg.get("url"):
        form["url"] = msg["url"][:512]
        form["url_title"] = msg.get("url_title", "Open")[:100]
    for attempt in (1, 2):
        try:
            r = http(PUSHOVER, "POST", {"Content-Type": "application/x-www-form-urlencoded"},
                     urllib.parse.urlencode(form).encode())
            return r.get("status") == 1
        except HttpError as e:
            if 400 <= e.status < 500:     # bad token or user key: retrying will not help
                log(f"pushover refused the message: HTTP {e.status}")
                return False
        except Exception as e:
            log(f"pushover error: {type(e).__name__}")
        time.sleep(1.5)
    return False


# ---------------------------------------------------------------- Notion

def notion_headers(env, version="2022-06-28"):
    return {"Authorization": f"Bearer {env['NOTION_TOKEN']}", "Notion-Version": version,
            "Content-Type": "application/json"}


def notion_rows(env):
    """Every row with Status = Pending or Config, oldest first."""
    body = json.dumps({
        "filter": {"or": [{"property": "Status", "select": {"equals": "Pending"}},
                          {"property": "Status", "select": {"equals": "Config"}}]},
        "sorts": [{"timestamp": "created_time", "direction": "ascending"}],
        "page_size": 50}).encode()
    ds = env.get("NOTION_DATA_SOURCE_ID")
    if ds:   # newer Notion API, for workspaces where the database endpoint is refused
        r = http(f"{NOTION}/data_sources/{ds}/query", "POST", notion_headers(env, "2025-09-03"), body)
    else:
        r = http(f"{NOTION}/databases/{env['NOTION_DB_ID']}/query", "POST", notion_headers(env), body)
    return [row_view(p) for p in r.get("results", [])]


def plain(prop, kind):
    return "".join(t.get("plain_text", "") for t in (prop or {}).get(kind) or [])


def row_view(page):
    pr = page.get("properties", {})
    sel = lambda k: ((pr.get(k) or {}).get("select") or {}).get("name") or ""
    return {"id": page["id"], "name": plain(pr.get("Name"), "title").strip(),
            "body": plain(pr.get("Body"), "rich_text"), "status": sel("Status"),
            "priority": sel("Priority"), "link": (pr.get("Link") or {}).get("url") or "",
            "created": page.get("created_time", ""), "edited": page.get("last_edited_time", "")}


def rich_text(s):
    """Notion caps one text object at 2,000 characters, so long text goes in pieces."""
    return [{"type": "text", "text": {"content": s[i:i + 1900]}} for i in range(0, len(s), 1900)] or \
           [{"type": "text", "text": {"content": ""}}]


def notion_patch(env, page_id, props):
    http(f"{NOTION}/pages/{page_id}", "PATCH", notion_headers(env), json.dumps({"properties": props}).encode())


def set_status(env, page_id, status):
    notion_patch(env, page_id, {"Status": {"select": {"name": status}}})


def save_state(env, page_id, state):
    notion_patch(env, page_id, {"Body": {"rich_text": rich_text(json.dumps(state, separators=(",", ":")))}})


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def holdings_list(body):
    """The HOLDINGS row: comma-separated Yahoo symbols. Entries starting with # are notes
    (the Claude task leaves "#synced 2026-12-22" there once a day) and are skipped."""
    return [s.strip() for s in body.replace("\n", ",").split(",") if s.strip() and not s.strip().startswith("#")]


# ---------------------------------------------------------------- reminders

def pat_reminder(cfg, today):
    """The cron-job.org jobs stop silently when the GitHub token expires. Warn before."""
    if not cfg.get("pat_created"):
        return None
    try:
        expires = date.fromisoformat(cfg["pat_created"]) + timedelta(days=int(cfg["pat_lifetime_days"]))
    except ValueError:
        return None
    left = (expires - today).days
    if left > int(cfg["pat_warn_days"]):
        return None
    when = f"expires in {left} days" if left > 1 else "expires TOMORROW" if left == 1 else \
           "expires TODAY" if left == 0 else "has probably EXPIRED"
    return {"title": "GitHub token " + when,
            "message": f"The token cron-job.org uses to start the alerts {when} ({expires.isoformat()}). "
                       "Make a new one, paste it into the cron-job.org jobs, and update pat_created in config.json.",
            "priority": 1 if left <= 1 else 0}


# ---------------------------------------------------------------- one run

def run(env, cfg, now=None, dry=False, io=None):
    """io lets the tests swap the network calls; real runs use the functions above."""
    io = io or {}
    rows_fn = io.get("rows", notion_rows)
    quotes_fn = io.get("quotes", fetch_quotes)
    push_fn = io.get("push", pushover_send)
    status_fn = io.get("status", set_status)
    state_fn = io.get("state", save_state)
    now = now or datetime.now(timezone.utc)
    today = now.date().isoformat()

    rows = rows_fn(env)
    hold = next((r for r in rows if r["status"] == "Config" and r["name"].upper() == "HOLDINGS"), None)
    srow = next((r for r in rows if r["status"] == "Config" and r["name"].upper() == "STATE"), None)
    if not hold or not srow:
        raise RuntimeError("the Notion database must have Config rows named HOLDINGS and STATE")
    symbols = holdings_list(hold["body"])
    try:
        state = json.loads(srow["body"] or "{}")
    except ValueError:
        state = {}
    seen = state.setdefault("m", {})          # symbol -> [day, direction, level]
    before = json.dumps(state, sort_keys=True)
    sent = {"moves": 0, "outbox": 0, "expired": 0, "reminders": 0}

    def push(msg):
        if dry:
            log(f"[dry-run] would push: {msg['title']} | {msg['message']}")
            return True
        return push_fn(msg, env)

    # 1. price check
    active = [s for s in symbols if market_open(s, now)]
    checked = 0
    if active and state.get("pause", 0) > now.timestamp():
        log("price check paused after rate limiting; will resume shortly")
    elif active:
        results = quotes_fn(active, now, cfg["confirm_bars"])
        rate = sum(1 for _, e in results if e == "rate")
        bad = [(s, e) for s, (q, e) in zip(active, results) if e]
        if rate * 2 >= len(active):
            state["pause"] = int(now.timestamp()) + 600   # back off for 10 minutes
        for s, e in bad:
            detail(f"no price for {s}: {e}")
        if len(bad) == len(active):
            state["fail"] = state.get("fail", 0) + 1
        else:
            state.pop("fail", None)
        for s, (q, e) in zip(active, results):
            if not q:
                continue
            checked += 1
            alert, new_seen = evaluate_move(q, seen.get(s), cfg)
            if alert and push(move_message(alert, cfg)):
                seen[s] = new_seen
                sent["moves"] += 1
                detail(f"alerted {s} {alert['pct']:+.1f}%")
    # forget entries from earlier days and for names no longer held
    cutoff = (now - timedelta(days=3)).date().isoformat()
    for s in [k for k, v in seen.items() if v[0] < cutoff or k not in symbols]:
        del seen[s]

    # 2. outbox
    max_age = timedelta(hours=float(cfg["outbox_max_age_hours"]))
    for r in [r for r in rows if r["status"] == "Pending"][: int(cfg["outbox_max_per_run"])]:
        if not r["name"] and not r["body"]:
            continue                                    # a row still being written
        if r["created"] and now - parse_time(r["created"]) > max_age:
            if not dry:
                status_fn(env, r["id"], "Expired")
            sent["expired"] += 1
            continue
        msg = {"title": r["name"] or "Alert", "message": r["body"] or r["name"],
               "priority": 1 if r["priority"] == "high" else 0}
        if r["link"].startswith("https://"):
            msg.update(url=r["link"], url_title="Open source")
        if push(msg):
            if not dry:
                status_fn(env, r["id"], "Sent")
            sent["outbox"] += 1

    # 3. reminders, once a day each
    def daily(key, msg):
        if msg and state.get(key) != today and push(msg):
            state[key] = today
            sent["reminders"] += 1

    daily("pat", pat_reminder(cfg, now.date()))
    if hold["edited"] and now - parse_time(hold["edited"]) > timedelta(days=float(cfg["holdings_stale_days"])):
        daily("stale", {"title": "Holdings list is stale",
                        "message": f"The HOLDINGS row in Notion has not been refreshed for {cfg['holdings_stale_days']}+ days. "
                                   "The hourly Claude task may have stopped.", "priority": 0})
    if state.get("fail", 0) >= int(cfg["feed_fail_runs"]):
        daily("feed", {"title": "Price feed is down",
                       "message": "The alert script has had no prices for a while, so the 10% alert is not working. "
                                  "Check the latest runs in the repository's Actions tab.", "priority": 0})

    # 4. state
    if not dry and json.dumps(state, sort_keys=True) != before:
        state_fn(env, srow["id"], state)

    log(f"holdings {len(symbols)}, markets open for {len(active)}, priced {checked}; "
        f"pushed: {sent['moves']} moves, {sent['outbox']} from outbox, {sent['reminders']} reminders; "
        f"expired {sent['expired']}")
    return sent


def selftest(env, cfg):
    """Checks every connection in turn and says plainly which one is wrong."""
    ok = True
    missing = [k for k in ("PUSHOVER_APP_TOKEN", "PUSHOVER_USER_KEY", "NOTION_TOKEN", "NOTION_DB_ID") if not env.get(k)]
    if missing:
        log("FAIL secrets missing: " + ", ".join(missing))
        return False
    try:
        rows = notion_rows(env)
        names = {r["name"].upper() for r in rows if r["status"] == "Config"}
        if {"HOLDINGS", "STATE"} <= names:
            hold = next(r for r in rows if r["name"].upper() == "HOLDINGS")
            n = len(holdings_list(hold["body"]))
            log(f"OK   Notion: found HOLDINGS ({n} symbols) and STATE")
        else:
            ok = False
            log("FAIL Notion: connected, but the HOLDINGS and STATE rows were not found. "
                "Is the Alert hub database shared with your integration?")
    except Exception as e:
        ok = False
        rows = []
        log(f"FAIL Notion: {e}")
    try:
        now = datetime.now(timezone.utc)
        payload = http(YAHOO.format(host="query1", sym="SPY"), headers={"User-Agent": UA})
        price = payload["chart"]["result"][0]["meta"]["regularMarketPrice"]
        log(f"OK   Price feed: SPY {price}")
        hold = next((r for r in rows if r["name"].upper() == "HOLDINGS"), None)
        if hold:
            syms = holdings_list(hold["body"])
            unknown = [s for s, (q, e) in zip(syms, fetch_quotes(syms, now)) if e == "unknown"]
            if unknown:
                ok = False
                log(f"FAIL Price feed does not know {len(unknown)} of your symbols" +
                    (": " + ", ".join(unknown) if env.get("LOG_DETAIL") == "1" else " (set LOG_DETAIL=1 to see which)"))
            else:
                log(f"OK   Price feed recognises all {len(syms)} symbols")
    except Exception as e:
        ok = False
        log(f"FAIL Price feed: {e}")
    if pushover_send({"title": "Portfolio alerts: test", "message": "The alert script can reach your phone.", "priority": 0}, env):
        log("OK   Pushover: test message sent, check your phone")
    else:
        ok = False
        log("FAIL Pushover: the test message was refused. Check PUSHOVER_APP_TOKEN and PUSHOVER_USER_KEY.")
    return ok


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--mode", default="check", choices=["check", "dry-run", "selftest"])
    args = ap.parse_args(argv)
    env, cfg = dict(os.environ), load_config()
    if args.mode == "selftest":
        return 0 if selftest(env, cfg) else 1
    try:
        run(env, cfg, dry=args.mode == "dry-run")
    except Exception as e:
        # A failed run every minute would bury the inbox in GitHub emails, so only the
        # problems that need fixing by hand (bad secrets, missing rows) exit non-zero.
        log(f"run failed: {e}")
        return 1 if isinstance(e, (RuntimeError, KeyError)) or (isinstance(e, HttpError) and e.status in (400, 401, 403, 404)) else 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
