"""Run with:  python3 -m unittest discover -s tests -v     (no network needed)"""
import json
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import alerts as A

CFG = dict(A.DEFAULTS)
NY_OPEN = 1797863400     # 21 Dec 2026 09:30 New York, from a real Yahoo answer
NY_CLOSE = 1797886800    # 16:00 New York
NOW = datetime.fromtimestamp(NY_OPEN + 3600, timezone.utc)          # 10:30 New York, a Monday


def payload(prev, closes, start=NY_OPEN, tz="America/New_York", currency="USD"):
    """Same shape as query1.finance.yahoo.com/v8/finance/chart/<symbol>."""
    return {"chart": {"result": [{
        "meta": {"currency": currency, "exchangeTimezoneName": tz, "chartPreviousClose": prev,
                 "currentTradingPeriod": {"regular": {"start": NY_OPEN, "end": NY_CLOSE}}},
        "timestamp": [start + 60 * i for i in range(len(closes))],
        "indicators": {"quote": [{"close": closes}]}}], "error": None}}


def quote(sym, prev, closes, **kw):
    return A.parse_quote(sym, payload(prev, closes, **kw), NOW, CFG["confirm_bars"])


class ParseQuote(unittest.TestCase):
    def test_regular_session(self):
        q = quote("AMD", 100.0, [101, None, 111.0, 112.0])
        self.assertAlmostEqual(q["pct"], 12.0)
        self.assertEqual([round(p) for p in q["pcts"]], [11, 12])
        self.assertEqual((q["phase"], q["day"], q["currency"]), ("regular", "2026-12-21", "USD"))

    def test_gaps_are_skipped(self):
        q = quote("AMD", 100.0, [111.0, None, None, 112.0, None])
        self.assertEqual(q["last"], 112.0)
        self.assertEqual(q["bars"], 2)

    def test_pre_market_and_after_hours(self):
        self.assertEqual(quote("AMD", 100.0, [90, 89], start=NY_OPEN - 3600)["phase"], "pre-market")
        late = datetime.fromtimestamp(NY_CLOSE + 1800, timezone.utc)
        q = A.parse_quote("AMD", payload(100.0, [90, 89], start=NY_CLOSE + 60), late, 2)
        self.assertEqual(q["phase"], "after hours")

    def test_yesterdays_data_is_ignored(self):
        self.assertIsNone(quote("AMD", 100.0, [120, 121], start=NY_OPEN - 86400))

    def test_bad_answers(self):
        self.assertIsNone(A.parse_quote("X", {"chart": {"result": None, "error": {"code": "Not Found"}}}, NOW))
        self.assertIsNone(quote("AMD", 0, [120, 121]))
        self.assertIsNone(quote("AMD", 100.0, [None, None]))
        self.assertIsNone(A.parse_quote("X", {}, NOW))


class TenPercentRule(unittest.TestCase):
    def ev(self, closes, seen=None, prev=100.0):
        return A.evaluate_move(quote("AMD", prev, closes), seen, CFG)

    def test_levels(self):
        self.assertEqual([A.move_level(p, 10, 5) for p in (9.99, 10, 14.9, -15, 23.4)], [0, 10, 10, 15, 20])

    def test_under_threshold_is_silent(self):
        self.assertEqual(self.ev([109.9, 109.5]), (None, None))

    def test_fires_up_and_down(self):
        a, seen = self.ev([110.5, 111.0])
        self.assertEqual((a["direction"], a["level"], seen), ("u", 10, ["2026-12-21", "u", 10]))
        a, seen = self.ev([89.0, 88.0])
        self.assertEqual((a["direction"], a["level"]), ("d", 10))

    def test_one_bad_print_does_not_fire(self):
        self.assertIsNone(self.ev([103.0, 112.0])[0])       # only the latest price is over
        self.assertIsNone(self.ev([112.0])[0])              # nothing to confirm it with
        self.assertIsNone(self.ev([112.0, 88.0])[0])        # prices disagree

    def test_no_repeat_at_the_same_level(self):
        seen = ["2026-12-21", "u", 10]
        self.assertIsNone(self.ev([112.0, 114.9], seen)[0])

    def test_fires_again_five_points_further(self):
        seen = ["2026-12-21", "u", 10]
        self.assertIsNone(self.ev([114.0, 116.0], seen)[0])  # one price over 15 is not enough
        a, seen = self.ev([115.5, 116.0], seen)
        self.assertEqual((a["level"], seen[2]), (15, 15))

    def test_fires_on_a_flip_and_on_a_new_day(self):
        self.assertEqual(self.ev([89.0, 88.5], ["2026-12-21", "u", 15])[0]["direction"], "d")
        self.assertIsNotNone(self.ev([111.0, 111.5], ["2026-12-18", "u", 20])[0])

    def test_message(self):
        a, _ = self.ev([89.0, 88.0])
        m = A.move_message(a, CFG)
        self.assertEqual(m["title"], "AMD -12.0% today")
        self.assertIn("down 12.0%", m["message"])
        self.assertIn("$88.00", m["message"])
        self.assertEqual(m["url"], "https://finance.yahoo.com/quote/AMD")
        self.assertEqual(A.display("MOG-A"), "MOG A")
        self.assertEqual(A.display("VUAG.L"), "VUAG")
        self.assertEqual(A.money(1234.5, "GBp"), "1,234.50p")


class Markets(unittest.TestCase):
    def at(self, y, m, d, hh, mm):
        return datetime(y, m, d, hh, mm, tzinfo=timezone.utc)

    def test_us_hours_include_pre_and_post(self):
        self.assertTrue(A.market_open("AMD", self.at(2026, 12, 21, 9, 30)))     # 04:30 New York
        self.assertTrue(A.market_open("AMD", self.at(2026, 12, 22, 0, 30)))     # 19:30 New York, Monday
        self.assertFalse(A.market_open("AMD", self.at(2026, 12, 21, 8, 30)))    # 03:30 New York
        self.assertFalse(A.market_open("AMD", self.at(2026, 12, 19, 15, 0)))    # Saturday

    def test_london_hours(self):
        self.assertTrue(A.market_open("VUAG.L", self.at(2026, 12, 21, 8, 0)))
        self.assertFalse(A.market_open("VUAG.L", self.at(2026, 12, 21, 17, 0)))
        self.assertTrue(A.market_open("VUAG.L", self.at(2026, 7, 1, 7, 0)))     # 08:00 London in summer


class Reminders(unittest.TestCase):
    def test_token_expiry(self):
        cfg = dict(CFG, pat_created="2026-10-01")                # expires 30 Dec 2026
        self.assertIsNone(A.pat_reminder(cfg, date(2026, 12, 20)))
        self.assertIn("in 7 days", A.pat_reminder(cfg, date(2026, 12, 23))["title"])
        self.assertIn("TODAY", A.pat_reminder(cfg, date(2026, 12, 30))["title"])
        self.assertIn("EXPIRED", A.pat_reminder(cfg, date(2027, 1, 3))["title"])
        self.assertIsNone(A.pat_reminder(CFG, date(2026, 12, 30)))   # not configured

    def test_long_text_is_split_for_notion(self):
        parts = A.rich_text("x" * 4500)
        self.assertEqual([len(p["text"]["content"]) for p in parts], [1900, 1900, 700])


class World:
    """Stands in for Notion, the price feed and Pushover."""
    def __init__(self, holdings="AMD,NVDA,VUAG.L", state=None, pending=(), edited=None):
        iso = lambda t: t.isoformat().replace("+00:00", "Z")
        self.rows = [
            {"id": "H", "name": "HOLDINGS", "body": holdings, "status": "Config", "priority": "", "link": "",
             "created": iso(NOW), "edited": iso(edited or NOW)},
            {"id": "S", "name": "STATE", "body": json.dumps(state or {}), "status": "Config", "priority": "", "link": "",
             "created": iso(NOW), "edited": iso(NOW)}]
        for i, (name, body, age_h, prio, link) in enumerate(pending):
            self.rows.append({"id": f"P{i}", "name": name, "body": body, "status": "Pending", "priority": prio,
                              "link": link, "created": iso(NOW - timedelta(hours=age_h)), "edited": iso(NOW)})
        self.quotes, self.errors, self.pushed, self.statuses, self.saved, self.push_ok = {}, {}, [], {}, None, True
        self.asked = []

    def io(self):
        def quotes(symbols, now, need):
            self.asked = list(symbols)
            return [(self.quotes.get(s), self.errors.get(s)) for s in symbols]
        def push(msg, env):
            self.pushed.append(msg)
            return self.push_ok
        return {"rows": lambda env: self.rows, "quotes": quotes, "push": push,
                "status": lambda env, pid, st: self.statuses.__setitem__(pid, st),
                "state": lambda env, pid, st: setattr(self, "saved", json.loads(json.dumps(st)))}

    def run(self, **kw):
        return A.run({}, CFG, now=NOW, io=self.io(), **kw)


class WholeRun(unittest.TestCase):
    def test_quiet_run_writes_nothing(self):
        w = World()
        w.quotes = {"AMD": quote("AMD", 100, [101, 102])}
        w.run()
        self.assertEqual((w.pushed, w.saved, w.statuses), ([], None, {}))
        self.assertEqual(w.asked, ["AMD", "NVDA", "VUAG.L"])      # 10:30 New York = 15:30 London

    def test_move_is_pushed_once(self):
        w = World()
        w.quotes = {"AMD": quote("AMD", 100, [111, 112])}
        w.run()
        self.assertEqual([m["title"] for m in w.pushed], ["AMD +12.0% today"])
        self.assertEqual(w.saved["m"], {"AMD": ["2026-12-21", "u", 10]})
        again = World(state=w.saved)
        again.quotes = w.quotes
        again.run()
        self.assertEqual(again.pushed, [])

    def test_failed_push_is_retried_next_run(self):
        w = World()
        w.quotes = {"AMD": quote("AMD", 100, [111, 112])}
        w.push_ok = False
        w.run()
        self.assertEqual(len(w.pushed), 1)
        self.assertIsNone(w.saved)                       # nothing recorded, so the next run tries again

    def test_outbox_sent_expired_and_blank(self):
        w = World(pending=[("NVDA: guide cut", "Details", 0.5, "high", "https://example.com/a"),
                           ("Old news", "Stale", 5, "normal", ""), ("", "", 0.1, "", "")])
        w.run()
        self.assertEqual(len(w.pushed), 1)
        self.assertEqual((w.pushed[0]["title"], w.pushed[0]["priority"], w.pushed[0]["url"]),
                         ("NVDA: guide cut", 1, "https://example.com/a"))
        self.assertEqual(w.statuses, {"P0": "Sent", "P1": "Expired"})

    def test_outbox_row_stays_pending_when_push_fails(self):
        w = World(pending=[("A", "B", 0.5, "normal", "")])
        w.push_ok = False
        w.run()
        self.assertEqual(w.statuses, {})

    def test_dry_run_changes_nothing(self):
        w = World(pending=[("A", "B", 0.5, "normal", "")])
        w.quotes = {"AMD": quote("AMD", 100, [111, 112])}
        w.run(dry=True)
        self.assertEqual((w.pushed, w.statuses, w.saved), ([], {}, None))

    def test_rate_limit_pauses_then_resumes(self):
        w = World()
        w.errors = {"AMD": "rate", "NVDA": "rate", "VUAG.L": "rate"}
        w.run()
        self.assertGreater(w.saved["pause"], NOW.timestamp())
        self.assertEqual(w.saved["fail"], 1)
        paused = World(state=w.saved)
        paused.run()
        self.assertEqual(paused.asked, [])               # no price calls while paused

    def test_feed_down_warns_once_a_day(self):
        w = World(state={"fail": 29})
        w.errors = {"AMD": "TimeoutError", "NVDA": "TimeoutError", "VUAG.L": "TimeoutError"}
        w.run()
        self.assertEqual([m["title"] for m in w.pushed], ["Price feed is down"])
        again = World(state=w.saved)
        again.errors = w.errors
        again.run()
        self.assertEqual(again.pushed, [])

    def test_stale_holdings_warning(self):
        w = World(edited=NOW - timedelta(days=6))
        w.run()
        self.assertEqual([m["title"] for m in w.pushed], ["Holdings list is stale"])

    def test_sold_names_and_old_days_are_forgotten(self):
        w = World(holdings="AMD", state={"m": {"AMD": ["2026-12-21", "u", 10], "NVDA": ["2026-12-21", "d", 10],
                                                "TSLA": ["2026-12-01", "u", 10]}})
        w.run()
        self.assertEqual(w.saved["m"], {"AMD": ["2026-12-21", "u", 10]})

    def test_sync_marker_in_holdings_is_not_a_symbol(self):
        self.assertEqual(A.holdings_list("AMD, MOG-A,\nVUAG.L,#synced 2026-12-22,"), ["AMD", "MOG-A", "VUAG.L"])
        w = World(holdings="AMD,#synced 2026-12-21")
        w.run()
        self.assertEqual(w.asked, ["AMD"])

    def test_missing_config_rows_is_an_error(self):
        w = World()
        w.rows = w.rows[:1]
        with self.assertRaises(RuntimeError):
            w.run()

    def test_notion_row_view(self):
        page = {"id": "x", "created_time": "2026-12-21T10:00:00.000Z", "last_edited_time": "2026-12-21T10:01:00.000Z",
                "properties": {"Name": {"title": [{"plain_text": "AMD: "}, {"plain_text": "news"}]},
                               "Body": {"rich_text": [{"plain_text": "a"}, {"plain_text": "b"}]},
                               "Status": {"select": {"name": "Pending"}}, "Priority": {"select": None},
                               "Link": {"url": None}}}
        r = A.row_view(page)
        self.assertEqual((r["name"], r["body"], r["status"], r["priority"], r["link"]), ("AMD: news", "ab", "Pending", "", ""))
        self.assertEqual(A.parse_time(r["created"]).tzinfo is not None, True)


if __name__ == "__main__":
    unittest.main()
