import datetime as dt
import importlib.util
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout

from _load import ROOT, load

spec = importlib.util.spec_from_file_location("autotrader", os.path.join(ROOT, "autotrader", "autotrader.py"))
at = importlib.util.module_from_spec(spec)
spec.loader.exec_module(at)
journal = load("trader-journal", "journal")

NY = at.NY
DAY = dt.date(2026, 10, 19)


def t(h, m):
    return dt.datetime(DAY.year, DAY.month, DAY.day, h, m, tzinfo=NY)


def bar(h, m, o, hi, lo, c, v=100000):
    return {"t": t(h, m), "o": o, "h": hi, "l": lo, "c": c, "v": v}


# TSLA: range 354.47-362.18 over 9:30-9:45, first close above the high on the 10:10 bar (done 10:15).
TSLA = [bar(9, 30, 356, 362.18, 354.47, 358), bar(9, 35, 358, 361, 356, 360), bar(9, 40, 360, 361.5, 359, 360.5),
        bar(9, 45, 360.5, 362, 359.5, 361), bar(9, 50, 361, 362.1, 360, 361.9), bar(9, 55, 361.9, 362.0, 360.5, 361),
        bar(10, 0, 361, 362, 360, 361.5), bar(10, 5, 361.5, 362.1, 361, 362), bar(10, 10, 362, 364.5, 361.8, 364.18),
        bar(10, 15, 364.18, 366, 363.5, 365)]
# AAPL: never leaves its range.
AAPL = [bar(9, 30, 250, 252, 249, 251), bar(9, 35, 251, 251.5, 250, 250.5), bar(9, 40, 250.5, 251, 249.5, 250),
        bar(9, 45, 250, 250.8, 249.6, 250.2), bar(9, 50, 250.2, 251, 249.8, 250.9), bar(10, 0, 250.9, 251.9, 250.5, 251.8)]


class FakeBroker:
    """Bars by symbol, orders that fill when told to. Like Alpaca, a bracket's legs hold its shares until they
    are canceled, a cancel takes `cancel_lag` position reads to land, the flat open-orders list shows the legs
    as orders of their own, and a close is refused with "insufficient qty" while any leg still holds shares.
    `broken_qty_available` reports 0 available shares forever; `refuse_close` names symbols whose single close
    always fails, so only close-all can liquidate them. `close_lag` makes a market close fill only after that
    many reads of the order, like Alpaca's paper engine at the open on 2026-10-30 (up to 2 min 42 s)."""

    def __init__(self, bars, cash=5000.0, cancel_lag=0, broken_qty_available=False, refuse_close=(), close_lag=0,
                 prev_closes=None, daily=None):
        self.all_bars = bars
        self.prev = prev_closes or {}
        self.daily = daily          # daily closes of the market symbol; an Exception instance is raised
        self.daily_calls = 0
        self.cash = cash
        self.cancel_lag = cancel_lag
        self.close_lag = close_lag
        self.broken_qty_available = broken_qty_available
        self.refuse_close = set(refuse_close)
        self.orders = {}
        self.legs = set()
        self.pos = {}           # symbol -> [qty, avg price]
        self.n = 0
        self.canceled = []
        self.closed = []
        self.submitted = []
        self.close_all_calls = 0

    def account(self):
        return {"cash": self.cash, "equity": self.cash, "buying_power": self.cash, "status": "ACTIVE"}

    def bars(self, symbols, start, end=None):
        return {s: [b for b in self.all_bars.get(s, []) if b["t"] >= start and (end is None or b["t"] < end)] for s in symbols}

    def prev_closes(self, symbols, day):
        return {s: self.prev[s] for s in symbols if s in self.prev}

    def daily_closes(self, symbol, day, sessions=200):
        self.daily_calls += 1
        if isinstance(self.daily, Exception):
            raise self.daily
        return list(self.daily or [])

    def _new(self, symbol, side, qty, typ, status="new"):
        self.n += 1
        o = {"id": "o%d" % self.n, "client_order_id": None, "symbol": symbol, "side": side, "status": status, "qty": qty,
             "filled_qty": 0.0, "filled_avg_price": None, "type": typ, "legs": []}
        self.orders[o["id"]] = o
        return o

    def submit_bracket(self, symbol, qty, stop, target, client_id):
        o = self._new(symbol, "buy", qty, "market")
        o["client_order_id"] = client_id
        o["legs"] = [self._new(symbol, "sell", qty, "limit", "held"), self._new(symbol, "sell", qty, "stop", "held")]
        o["legs"][0]["limit_price"], o["legs"][1]["stop_price"] = target, stop
        self.legs.update(l["id"] for l in o["legs"])
        self.submitted.append((symbol, qty, stop, target, client_id))
        return o

    def fill(self, order_id, price, qty=None, partial=False):
        o = self.orders[order_id]
        o["status"], o["filled_avg_price"], o["filled_qty"] = ("partially_filled" if partial else "filled"), price, qty or o["qty"]
        if not partial:
            for leg in o["legs"]:
                leg["status"] = "new"
        q, sym = o["filled_qty"], o["symbol"]
        if o["side"] == "buy":
            held, avg = self.pos.get(sym, [0.0, 0.0])
            self.pos[sym] = [held + q, (held * avg + q * price) / (held + q)]
        elif sym in self.pos:
            self.pos[sym][0] -= q
            if self.pos[sym][0] <= 1e-9:
                del self.pos[sym]

    def order(self, order_id):
        o = self.orders[order_id]
        if o.get("close_lag"):
            o["close_lag"] -= 1
            if o["close_lag"] <= 0:
                del o["close_lag"]
                self.fill(order_id, 360.00)
        return o

    def open_orders(self, symbol=None):
        return [o for o in self.orders.values() if o["status"] in ("new", "held", "partially_filled")
                and (symbol is None or o["symbol"] == symbol)]

    def cancel(self, order_id):
        self.orders[order_id]["status"] = "pending_cancel" if self.cancel_lag else "canceled"
        self.orders[order_id]["lag"] = self.cancel_lag
        self.canceled.append(order_id)

    def _held(self, symbol):
        return any(self.orders[i]["symbol"] == symbol and self.orders[i]["status"] in ("new", "held", "pending_cancel")
                   for i in self.legs)

    def position(self, symbol):
        for o in self.orders.values():
            if o["status"] == "pending_cancel":
                o["lag"] -= 1
                if o["lag"] <= 0:
                    o["status"] = "canceled"
        if symbol not in self.pos:
            return None
        qty = self.pos[symbol][0]
        avail = 0.0 if (self._held(symbol) or self.broken_qty_available) else qty
        return {"symbol": symbol, "qty": qty, "qty_available": avail, "avg_entry_price": self.pos[symbol][1]}

    def close_position(self, symbol):
        if self._held(symbol) or symbol in self.refuse_close:
            raise RuntimeError('{"code":40310000,"message":"insufficient qty available for order"}')
        o = self._new(symbol, "sell", self.pos[symbol][0], "market")
        self.closed.append(symbol)
        if self.close_lag:
            o["close_lag"] = self.close_lag
        else:
            self.fill(o["id"], 360.00)
        return o

    def close_all_positions(self):
        self.close_all_calls += 1
        for o in self.orders.values():
            if o["status"] in ("new", "held", "pending_cancel", "partially_filled"):
                o["status"] = "canceled"
        out = {}
        for symbol in list(self.pos):
            o = self._new(symbol, "sell", self.pos[symbol][0], "market")
            self.closed.append(symbol)
            self.fill(o["id"], 359.00)
            out[symbol] = o
        return out

    def positions(self):
        return [{"symbol": s, "qty": q, "avg_entry_price": p} for s, (q, p) in self.pos.items()]


# SPY on the same day: range 600.00-603.00. MARKET_WEAK closes under 600.00 from the 10:00 bar on; MARKET_OK never does.
def spy(closes):
    rows = [bar(9, 30, 601, 603, 600, 602), bar(9, 35, 602, 602.5, 601, 601.5), bar(9, 40, 601.5, 602, 600.5, 601)]
    h, m = 9, 45
    for c in closes:
        rows.append(bar(h, m, c, c + 0.5, c - 0.5, c))
        m += 5
        if m == 60:
            h, m = h + 1, 0
    return rows


MARKET_WEAK = spy([601, 600.5, 600.2, 599.5, 599.0, 598.6, 598.0, 597.5])
MARKET_OK = spy([601, 601.5, 602, 602.5, 603, 603.4, 604, 604.2])


class Clock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now = self.now + dt.timedelta(seconds=seconds)


class RuleTest(unittest.TestCase):
    def test_trend_check(self):
        up, down = [100.0] * 199 + [101.0], [100.0] * 199 + [99.0]
        self.assertEqual(at.trend_check("", down), ("ok", None))
        self.assertEqual(at.trend_check("spy_below_sma200", up)[0], "ok")
        verdict, why = at.trend_check("spy_below_sma200", down)
        self.assertEqual(verdict, "skip")
        self.assertIn("SPY closed 99.00, under its 200-day average 100.00", why)
        self.assertEqual(at.trend_check("spy_below_sma200", [100.0] * 200)[0], "ok")       # on the average is not under it
        self.assertEqual(at.trend_check("spy_below_sma200", [1.0] * 300 + up)[0], "ok")    # only the last 200 count
        verdict, why = at.trend_check("spy_below_sma200", up[:150])
        self.assertEqual(verdict, "skip")                                                 # too little history: no trading
        self.assertIn("150 daily closes", why)

    def test_opening_range_needs_all_bars(self):
        self.assertIsNone(at.opening_range(TSLA[:2], 15, t(9, 30)))
        orr = at.opening_range(TSLA, 15, t(9, 30))
        self.assertEqual((orr["high"], orr["low"], orr["mid"]), (362.18, 354.47, 358.32))

    def test_breakout_is_the_first_completed_close_above_the_high_inside_the_window(self):
        orr = at.opening_range(TSLA, 15, t(9, 30))
        # At 10:14 the 10:10 bar is not complete.
        self.assertIsNone(at.breakout_bar(TSLA, orr, t(10, 14), t(9, 30), 15, t(9, 50), t(10, 30)))
        b = at.breakout_bar(TSLA, orr, t(10, 15, ), t(9, 30), 15, t(9, 50), t(10, 30))
        self.assertEqual(b["t"], t(10, 10))
        # Window closed before the breakout: nothing.
        self.assertIsNone(at.breakout_bar(TSLA, orr, t(10, 15), t(9, 30), 15, t(9, 50), t(10, 0)))
        # AAPL never breaks out.
        self.assertIsNone(at.breakout_bar(AAPL, at.opening_range(AAPL, 15, t(9, 30)), t(10, 15), t(9, 30), 15, t(9, 50), t(10, 30)))

    def test_a_bar_seen_a_slot_late_is_not_chased(self):
        orr = at.opening_range(TSLA, 15, t(9, 30))
        # At 10:20 the 10:10 breakout bar is a slot old; the 10:15 bar also closed above the high, so it is the entry.
        b = at.breakout_bar(TSLA, orr, t(10, 20), t(9, 30), 15, t(9, 50), t(10, 30))
        self.assertEqual(b["t"], t(10, 15))
        # At 10:25 both are stale: nothing.
        self.assertIsNone(at.breakout_bar(TSLA, orr, t(10, 25), t(9, 30), 15, t(9, 50), t(10, 30)))

    def test_plan_matches_the_pack_example(self):
        orr = at.opening_range(TSLA, 15, t(9, 30))
        plan, why = at.plan_for(TSLA[8], orr, 1.0, 0.15)
        self.assertIsNone(why)
        self.assertEqual((plan["entry"], plan["stop"], plan["target"], plan["risk_per_share"]), (364.18, 358.32, 370.04, 5.86))
        plan2, _ = at.plan_for(TSLA[8], orr, 2.0, 0.15)
        self.assertEqual(plan2["target"], 375.9)

    def test_entry_features_describe_the_breakout(self):
        orr = at.opening_range(TSLA, 15, t(9, 30))
        f = at.entry_features(TSLA, TSLA[8], orr, prev_close=350.0)
        self.assertEqual(f["or_width_pct"], round(7.71 / 358.32 * 100, 3))
        self.assertEqual((f["or_volume"], f["bar_volume"], f["bar_rel_volume"]), (300000, 100000, 1.0))
        self.assertEqual(f["break_pct"], round(2.0 / 362.18 * 100, 3))
        self.assertEqual(f["bar_range_pct"], round(2.7 / 364.18 * 100, 3))
        self.assertEqual(f["close_in_bar"], round(2.38 / 2.7, 3))
        self.assertEqual(f["minutes_after_range"], 25)          # 10:10 bar, range ended 09:45
        self.assertEqual(f["volume_before"], 800000)
        self.assertEqual(f["gap_pct"], round(6.0 / 350.0 * 100, 3))
        self.assertIsNone(at.entry_features(TSLA, TSLA[8], orr)["gap_pct"])

    def test_excursion_in_r(self):
        # entry 364.20, stop 358.32 (risk 5.88); only the 10:15 bar (h 366, l 363.5) sits between 10:15 and 11:40
        x = at.excursion(TSLA, 364.20, 358.32, t(10, 15), t(11, 40))
        self.assertEqual(x, {"mfe_r": round(1.8 / 5.88, 3), "mae_r": round(0.7 / 5.88, 3), "bars": 1})
        self.assertIsNone(at.excursion(TSLA, 364.20, 358.32, t(12, 0), t(13, 0)))
        self.assertIsNone(at.excursion(TSLA, 358.0, 358.32, t(10, 15), t(11, 40)))   # stop above entry: no R

    def test_market_check(self):
        so = t(9, 30)
        self.assertEqual(at.market_check("", [], t(10, 10), 15, so), ("ok", None))
        v, why = at.market_check("spy_below_range_low", MARKET_WEAK, t(10, 10), 15, so)
        self.assertEqual(v, "skip")
        self.assertIn("below its range low 600.00", why)
        self.assertEqual(at.market_check("spy_below_range_low", MARKET_OK, t(10, 10), 15, so)[0], "ok")
        # The market's bar for that slot is not published yet: wait, do not skip and do not trade.
        self.assertEqual(at.market_check("spy_below_range_low", MARKET_OK[:5], t(10, 10), 15, so)[0], "wait")
        self.assertEqual(at.market_check("spy_below_range_low", [], t(10, 10), 15, so)[0], "wait")

    def test_plan_refuses_a_stop_too_tight(self):
        orr = {"high": 100.0, "low": 99.9, "mid": 99.95}
        plan, why = at.plan_for({"t": t(10, 10), "c": 100.01, "v": 1}, orr, 2.0, 0.15)
        self.assertIsNone(plan)
        self.assertIn("too tight", why)

    def test_size_is_the_smallest_limit(self):
        cfg = {"budget": 5000, "cash_buffer_pct": 10, "max_position_pct": 75, "max_order_usd": 4000,
               "min_order_usd": 5, "max_loss_per_trade_usd": 50}
        qty, limit, _ = at.size_order(cfg, 364.18, 358.32, 5000)
        self.assertEqual((qty, limit), (8, "max loss per trade"))
        qty, limit, _ = at.size_order(cfg, 364.18, 300.0, 5000)
        self.assertEqual((qty, limit), (0, "under the minimum order"))   # 50 / 64.18 = 0 shares
        loose = dict(cfg, max_loss_per_trade_usd=5000, max_order_usd=3000)
        qty, limit, _ = at.size_order(loose, 364.18, 358.32, 5000)
        self.assertEqual((qty, limit), (8, "max order"))
        qty, limit, _ = at.size_order(cfg, 364.18, 358.32, 1000)   # cash 1000 minus the 10% budget buffer 500 = 1 share
        self.assertEqual((qty, limit), (1, "cash after the buffer"))


class NotifyTest(unittest.TestCase):
    def test_short_message_is_one_part(self):
        self.assertEqual(at.telegram_chunks("NO ENTRIES TODAY"), ["NO ENTRIES TODAY"])
        self.assertEqual(at.telegram_chunks(""), [])

    def test_long_report_is_split_at_line_ends(self):
        lines = ["excluded trade %03d: trend filter, SPY under its 200-day average" % i for i in range(130)]
        text = "\n".join(lines)
        self.assertGreater(len(text), 4096)
        parts = at.telegram_chunks(text)
        self.assertGreater(len(parts), 1)
        self.assertTrue(all(len(p) <= at.TELEGRAM_LIMIT for p in parts))
        self.assertEqual("\n".join(parts), text)          # nothing lost, no line cut in two

    def test_one_huge_line_is_cut(self):
        parts = at.telegram_chunks("head\n" + "x" * 9000 + "\ntail")
        self.assertTrue(all(len(p) <= at.TELEGRAM_LIMIT for p in parts))
        self.assertEqual("".join(parts).replace("\n", ""), "head" + "x" * 9000 + "tail")

    def test_notify_sends_every_part(self):
        d = tempfile.mkdtemp()
        sent = []

        class Resp:
            def read(self):
                return b"{}"

        def fake(url, data=None, timeout=None):
            sent.append(at.urllib.parse.parse_qs(data.decode())["text"][0])
            return Resp()

        real = at.urllib.request.urlopen
        os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"] = "t", "1"
        at.urllib.request.urlopen = fake
        try:
            text = "\n".join("line %04d %s" % (i, "y" * 60) for i in range(120))
            with redirect_stdout(io.StringIO()):
                at.notify(at.Paths(os.path.join(d, "trader")), text)
        finally:
            at.urllib.request.urlopen = real
            os.environ.pop("TELEGRAM_BOT_TOKEN", None)
            os.environ.pop("TELEGRAM_CHAT_ID", None)
            shutil.rmtree(d)
        self.assertGreater(len(sent), 1)
        self.assertTrue(all(len(p) <= 4096 for p in sent))
        self.assertEqual("\n".join(sent), text)


class RiskTest(unittest.TestCase):
    cfg = {"budget": 5000, "max_loss_per_trade_usd": 50, "max_daily_loss_usd": 150, "max_trades_per_day": 3,
           "min_reward_risk": 1.0, "no_entries_before": "09:45", "no_entries_after": "15:30", "blocked": ["GME"]}
    plan = {"risk_per_share": 5.86, "reward_risk": 2.0}

    def test_pass(self):
        ok, reasons, loss = at.risk_check(self.cfg, {"orders": []}, "2026-10-19", t(10, 15), self.plan, 8, "TSLA", False, 0.0)
        self.assertTrue(ok, reasons)
        self.assertEqual(loss, 46.88)

    def test_blocks(self):
        log = {"orders": [{"status": "placed", "side": "buy", "symbol": "TSLA", "date": "2026-10-19", "max_loss": 46.88}]}
        ok, reasons, _ = at.risk_check(self.cfg, log, "2026-10-19", t(10, 15), self.plan, 8, "TSLA", False, 46.88)
        self.assertFalse(ok)
        self.assertTrue(any("already traded" in r for r in reasons))
        ok, reasons, _ = at.risk_check(self.cfg, {"orders": []}, "2026-10-19", t(10, 15), self.plan, 8, "GME", False, 0)
        self.assertTrue(any("blocked" in r for r in reasons))
        ok, reasons, _ = at.risk_check(self.cfg, {"orders": []}, "2026-10-19", t(10, 15), self.plan, 8, "TSLA", True, 0)
        self.assertTrue(any("STOP" in r for r in reasons))
        ok, reasons, _ = at.risk_check(self.cfg, {"orders": []}, "2026-10-19", t(15, 40), self.plan, 8, "TSLA", False, 0)
        self.assertTrue(any("outside the entry window" in r for r in reasons))
        ok, reasons, _ = at.risk_check(self.cfg, {"orders": []}, "2026-10-19", t(10, 15), self.plan, 8, "TSLA", False, 120.0)
        self.assertTrue(any("daily limit" in r for r in reasons))
        ok, reasons, _ = at.risk_check(self.cfg, {"orders": []}, "2026-10-19", t(10, 15), self.plan, 9, "TSLA", False, 0)
        self.assertTrue(any("per-trade limit" in r for r in reasons))

    def test_realized_losses_count_against_the_day(self):
        log = {"orders": [
            {"status": "filled", "side": "buy", "symbol": "AMD", "date": "2026-10-19", "qty": "10", "price": 100, "at": "2026-10-19T09:55:00-04:00"},
            {"status": "filled", "side": "sell", "symbol": "AMD", "date": "2026-10-19", "qty": "10", "price": 88, "at": "2026-10-19T10:05:00-04:00"}]}
        self.assertEqual(at.realized_today(log, "2026-10-19"), -120.0)
        ok, reasons, _ = at.risk_check(self.cfg, log, "2026-10-19", t(10, 15), self.plan, 8, "TSLA", False, 0)
        self.assertFalse(ok)
        self.assertTrue(any("daily limit" in r for r in reasons))


class SessionTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.paths = at.Paths(os.path.join(self.dir, "trader"))
        os.makedirs(self.paths.root)
        with open(os.path.join(ROOT, ".claude", "skills", "trader-budget", "config.example.json")) as fh:
            self.cfg = json.load(fh)
        self.cfg["journal"] = {"cost_per_share_round_trip": 0.0}
        at.write_json(self.paths.config, self.cfg)
        self.auto = dict(at.DEFAULTS)
        self.auto.update({"symbols": ["TSLA", "AAPL"], "target_r": 1.0, "poll_seconds": 30})
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def run_day(self, broker, clock, hooks, close_at=None):
        """hooks: {time -> callable(broker, session)} fired once when the clock passes that time."""
        s = at.Session(broker, self.cfg, self.auto, self.paths, True, now_fn=clock, sleep_fn=clock.sleep,
                       close_at=close_at)
        fired = set()
        real_sleep = clock.sleep

        def sleep(seconds):
            real_sleep(seconds)
            for when, fn in hooks.items():
                if when not in fired and clock.now >= when:
                    fired.add(when)
                    fn(broker, s)
        s.sleep_fn = sleep
        with redirect_stdout(io.StringIO()):
            s.run()
        return s

    def test_a_full_day_target_hit(self):
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL}, prev_closes={"TSLA": 350.0})
        clock = Clock(t(9, 46))

        def fill_entry(b, s):
            b.fill(s.trades["TSLA"]["order_id"], 364.20)

        def fill_target(b, s):
            o = b.orders[s.trades["TSLA"]["order_id"]]
            b.fill(o["legs"][0]["id"], 370.04)

        s = self.run_day(broker, clock, {t(10, 16): fill_entry, t(11, 40): fill_target})
        self.assertEqual(len(broker.submitted), 1)
        sym, qty, stop, target, cid = broker.submitted[0]
        self.assertEqual((sym, qty, stop, target, cid), ("TSLA", 8, 358.32, 370.04, "at-20261019-TSLA"))
        self.assertTrue(s.trades["TSLA"]["exit_filled"])
        self.assertEqual(s.trades["TSLA"]["exit_by"], "target")
        self.assertNotIn("order_id", s.trades.get("AAPL", {}))
        self.assertEqual(broker.closed, [])     # nothing left to flatten
        log = at.read_json(self.paths.broker_log)
        statuses = [(r["status"], r.get("side")) for r in log["orders"]]
        self.assertEqual(statuses, [("approved", "buy"), ("placed", "buy"), ("filled", "buy"), ("filled", "sell")])
        trades, still_open = journal.trades_from_broker_log(log, 0.0)
        self.assertEqual(len(trades), 1)
        self.assertEqual(still_open, {})
        self.assertAlmostEqual(trades[0]["r"], (370.04 - 364.20) / (364.20 - 358.32), places=2)
        self.assertEqual(trades[0]["stop"], 358.32)
        # The features and the excursion are recorded, on the trade and in the broker log, and change nothing else.
        f = s.trades["TSLA"]["features"]
        self.assertEqual((f["minutes_after_range"], f["bar_rel_volume"], f["gap_pct"]), (25, 1.0, round(6.0 / 350.0 * 100, 3)))
        placed = [r for r in log["orders"] if r["status"] == "placed"][0]
        self.assertEqual(placed["features"], f)
        x = s.trades["TSLA"]["excursion"]
        self.assertEqual(x, {"mfe_r": round(1.8 / 5.88, 3), "mae_r": round(0.7 / 5.88, 3), "bars": 1})
        sell = [r for r in log["orders"] if r["status"] == "filled" and r["side"] == "sell"][0]
        self.assertEqual(sell["excursion"], x)

    def test_market_filter_skips_a_breakout_while_spy_is_under_its_range(self):
        self.auto.update({"market_filter": "spy_below_range_low", "market_symbol": "SPY"})
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL, "SPY": MARKET_WEAK})
        s = self.run_day(broker, Clock(t(9, 46)), {})
        self.assertEqual(broker.submitted, [])
        self.assertIn("market filter", s.trades["TSLA"]["skipped"])
        self.assertNotIn("SPY", s.trades)        # the market symbol is read, never traded
        with open(self.paths.log) as fh:
            self.assertIn("TSLA: SKIP (market filter", fh.read())

    def test_market_filter_lets_a_breakout_through_when_spy_holds(self):
        self.auto.update({"market_filter": "spy_below_range_low"})
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL, "SPY": MARKET_OK})
        clock = Clock(t(9, 46))
        self.run_day(broker, clock, {t(10, 16): lambda b, s: b.fill(s.trades["TSLA"]["order_id"], 364.20),
                                     t(11, 0): lambda b, s: b.fill(b.orders[s.trades["TSLA"]["order_id"]]["legs"][0]["id"], 370.04)})
        self.assertEqual([x[0] for x in broker.submitted], ["TSLA"])

    def test_trend_filter_places_nothing_while_spy_is_under_its_200_day_average(self):
        self.auto.update({"trend_filter": "spy_below_sma200", "market_symbol": "SPY"})
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL}, daily=[700.0] * 199 + [690.0])
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {})
        self.assertEqual(broker.submitted, [])
        self.assertEqual(s.trades, {})                    # no symbol is marked: the whole day is off
        self.assertEqual(broker.daily_calls, 1)           # read once, not on every poll
        self.assertLess(clock.now, t(10, 40))             # the day ends with the entry window
        with open(self.paths.log) as fh:
            log = fh.read()
        self.assertIn("NO ENTRIES TODAY (trend filter: SPY closed 690.00, under its 200-day average 699.95)", log)

    def test_trend_filter_lets_the_day_run_above_the_average(self):
        self.auto.update({"trend_filter": "spy_below_sma200"})
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL}, daily=[700.0] * 199 + [710.0])
        self.run_day(broker, Clock(t(9, 46)), {t(10, 16): lambda b, s: b.fill(s.trades["TSLA"]["order_id"], 364.20),
                                               t(11, 0): lambda b, s: b.fill(b.orders[s.trades["TSLA"]["order_id"]]["legs"][0]["id"], 370.04)})
        self.assertEqual([x[0] for x in broker.submitted], ["TSLA"])

    def test_trend_filter_fails_closed_when_the_closes_cannot_be_read(self):
        self.auto.update({"trend_filter": "spy_below_sma200"})
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL}, daily=RuntimeError("no data"))
        s = self.run_day(broker, Clock(t(9, 46)), {})
        self.assertEqual(broker.submitted, [])
        self.assertGreater(broker.daily_calls, 1)         # tried again on later polls
        with open(self.paths.log) as fh:
            self.assertEqual(fh.read().count("cannot read the daily closes"), 1)

    def test_trend_filter_off_never_asks_for_daily_closes(self):
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL}, daily=[700.0] * 199 + [690.0])
        self.run_day(broker, Clock(t(9, 46)), {t(10, 16): lambda b, s: b.fill(s.trades["TSLA"]["order_id"], 364.20),
                                               t(11, 0): lambda b, s: b.fill(b.orders[s.trades["TSLA"]["order_id"]]["legs"][0]["id"], 370.04)})
        self.assertEqual(broker.daily_calls, 0)
        self.assertEqual([x[0] for x in broker.submitted], ["TSLA"])

    def test_flat_by_closes_what_is_still_open(self):
        broker = FakeBroker({"TSLA": TSLA})
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {t(10, 16): lambda b, s: b.fill(s.trades["TSLA"]["order_id"], 364.20)})
        self.assertEqual(broker.closed, ["TSLA"])
        self.assertEqual(s.trades["TSLA"]["exit_by"], "flatten")
        self.assertGreaterEqual(clock.now, t(15, 55))
        legs = broker.orders[s.trades["TSLA"]["order_id"]]["legs"]
        self.assertTrue(all(l["id"] in broker.canceled for l in legs))
        log = at.read_json(self.paths.broker_log)
        self.assertEqual(log["orders"][-1]["side"], "sell")
        self.assertEqual(log["orders"][-1]["price"], 360.0)

    def test_flat_by_waits_until_the_broker_releases_the_shares(self):
        # 2026-10-29: the legs were canceled but the shares stayed held for ~10 s, and the close was refused.
        broker = FakeBroker({"TSLA": TSLA}, cancel_lag=8)
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {t(10, 16): lambda b, s: b.fill(s.trades["TSLA"]["order_id"], 364.20)})
        self.assertEqual(broker.closed, ["TSLA"])
        self.assertEqual(s.trades["TSLA"]["exit_by"], "flatten")
        self.assertEqual(broker.positions(), [])

    def test_a_position_left_from_an_earlier_day_is_closed_first(self):
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL})
        broker.pos["CRM"] = [8.0, 232.23]
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {})
        self.assertEqual(broker.closed[0], "CRM")
        self.assertTrue(s.trades["CRM"]["exit_filled"])
        sells = [r for r in at.read_json(self.paths.broker_log)["orders"] if r.get("side") == "sell"]
        self.assertEqual((sells[0]["symbol"], sells[0]["qty"], sells[0]["note"]), ("CRM", "8", "carried over"))
        self.assertLess(sells[0]["at"], at.ny_iso(t(9, 50)))   # before the first entry can trigger

    def test_a_close_that_fills_after_the_confirm_wait_is_still_recorded(self):
        # 2026-10-30: the three carried positions were closed at 09:31, Alpaca filled them 1 to 3 minutes later,
        # the autotrader had stopped waiting after 60 s and the sells never reached the journal.
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL}, close_lag=at.CONFIRM_WAIT_SECONDS // 2 + 10)
        broker.pos["CRM"] = [8.0, 232.23]
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {})
        self.assertEqual(broker.closed.count("CRM"), 1)          # one close, never re-sent
        self.assertEqual(broker.positions(), [])
        self.assertTrue(s.trades["CRM"]["exit_filled"])
        self.assertEqual(s.trades["CRM"]["exit_by"], "flatten")
        self.assertNotIn("close_order_id", s.trades["CRM"])
        sells = [r for r in at.read_json(self.paths.broker_log)["orders"]
                 if r.get("side") == "sell" and r["symbol"] == "CRM"]
        self.assertEqual(len(sells), 1)
        self.assertEqual((sells[0]["qty"], sells[0]["price"], sells[0]["note"]), ("8", 360.0, "carried over"))
        self.assertLess(sells[0]["at"], at.ny_iso(t(10, 0)))    # recorded on the next poll after it filled, not at 15:55
        log = open(self.paths.log).read()
        self.assertIn("not confirmed filled after %d s; still watching it" % at.CONFIRM_WAIT_SECONDS, log)
        self.assertNotIn("check the fills by hand", log)
        self.assertIn("0 entries + 1 carried over", log)

    def test_an_early_close_moves_flat_by_up(self):
        # 2026-11-27: the exchange closed at 13:00, flat-by stayed at 15:55, the closes were queued for the
        # next open and three positions sat over the weekend without stops.
        broker = FakeBroker({"TSLA": TSLA})
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {t(10, 16): lambda b, s: b.fill(s.trades["TSLA"]["order_id"], 364.20)},
                         close_at=t(13, 0))
        self.assertEqual(s.flat_by, t(12, 55))
        self.assertEqual(broker.closed, ["TSLA"])
        self.assertEqual(s.trades["TSLA"]["exit_by"], "flatten")
        self.assertLess(clock.now, t(13, 0))
        sell = at.read_json(self.paths.broker_log)["orders"][-1]
        self.assertEqual(sell["side"], "sell")
        self.assertLess(sell["at"], at.ny_iso(t(13, 0)))

    def test_a_normal_close_or_another_days_close_leaves_flat_by_alone(self):
        mk = lambda c: at.Session(FakeBroker({}), self.cfg, self.auto, self.paths, True, now_fn=Clock(t(9, 31)), close_at=c)
        self.assertEqual(mk(None).flat_by, t(15, 55))
        self.assertEqual(mk(t(16, 0)).flat_by, t(15, 55))
        self.assertEqual(mk(t(16, 0) + dt.timedelta(days=1)).flat_by, t(15, 55))
        self.assertEqual(at.todays_close({"now": t(9, 31), "next_close": t(13, 0)}), t(13, 0))
        self.assertIsNone(at.todays_close({"now": t(16, 30), "next_close": t(16, 0) + dt.timedelta(days=1)}))

    def earlier_day(self, broker, status):
        """Yesterday's TSLA trade whose close order was sent after the close and never confirmed."""
        o = broker._new("TSLA", "sell", 8.0, "market", status)
        prev = (DAY - dt.timedelta(days=1)).isoformat()
        at.write_json(self.paths.state, {prev: {"TSLA": {
            "order_id": "old", "qty": 8, "filled_qty": 8.0, "entry_filled": True, "entry_price": 350.0, "max_loss": 20.0,
            "exit_filled": False, "close_order_id": o["id"], "close_why": "flat by"}}})
        self.auto["symbols"] = ["AAPL"]
        return o, prev

    def test_a_close_order_of_an_earlier_day_that_filled_at_the_open_is_recorded(self):
        broker = FakeBroker({"AAPL": AAPL})
        o, prev = self.earlier_day(broker, "accepted")
        o["status"], o["filled_qty"], o["filled_avg_price"] = "filled", 8.0, 355.0
        s = self.run_day(broker, Clock(t(9, 31)), {})
        old = s.state[prev]["TSLA"]
        self.assertTrue(old["exit_filled"])
        self.assertEqual((old["exit_price"], old["exit_by"], old["exit_date"]), (355.0, "flatten", DAY.isoformat()))
        self.assertNotIn("close_order_id", old)
        self.assertNotIn("TSLA", s.trades)
        sells = [r for r in at.read_json(self.paths.broker_log)["orders"] if r.get("side") == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual((sells[0]["symbol"], sells[0]["qty"], sells[0]["price"], sells[0]["date"], sells[0]["note"]),
                         ("TSLA", "8", 355.0, DAY.isoformat(), "close order of %s" % prev))
        self.assertEqual(broker.closed, [])

    def test_a_close_order_of_an_earlier_day_still_pending_is_watched_not_sent_again(self):
        broker = FakeBroker({"AAPL": AAPL})
        o, prev = self.earlier_day(broker, "accepted")
        broker.pos["TSLA"] = [8.0, 350.0]
        s = self.run_day(broker, Clock(t(9, 31)), {t(9, 34): lambda b, s: b.fill(o["id"], 356.0)})
        self.assertEqual(broker.closed, [])                       # the queued order did the job
        self.assertEqual(s.state[prev]["TSLA"]["carried_to"], DAY.isoformat())
        self.assertTrue(s.trades["TSLA"]["exit_filled"])
        sells = [r for r in at.read_json(self.paths.broker_log)["orders"] if r.get("side") == "sell"]
        self.assertEqual(len(sells), 1)
        self.assertEqual((sells[0]["symbol"], sells[0]["price"]), ("TSLA", 356.0))
        self.assertLess(sells[0]["at"], at.ny_iso(t(9, 40)))

    def test_a_canceled_close_order_of_an_earlier_day_leaves_the_position_to_carried_over(self):
        broker = FakeBroker({"AAPL": AAPL})
        o, prev = self.earlier_day(broker, "canceled")
        broker.pos["TSLA"] = [8.0, 350.0]
        s = self.run_day(broker, Clock(t(9, 31)), {})
        self.assertEqual(broker.closed, ["TSLA"])
        self.assertNotIn("close_order_id", s.state[prev]["TSLA"])
        sells = [r for r in at.read_json(self.paths.broker_log)["orders"] if r.get("side") == "sell"]
        self.assertEqual([(r["symbol"], r["note"]) for r in sells], [("TSLA", "carried over")])

    def three(self, **kw):
        """Three symbols that all break out on the same bar."""
        broker = FakeBroker({"TSLA": TSLA, "NVDA": list(TSLA), "AMD": list(TSLA)}, **kw)
        self.auto["symbols"] = ["TSLA", "NVDA", "AMD"]
        return broker

    def fill_all(self, b, s):
        for sym in ("TSLA", "NVDA", "AMD"):
            b.fill(s.trades[sym]["order_id"], 364.20)

    def test_flat_by_closes_several_positions_within_one_wait(self):
        # 2026-10-29: three of five positions were not closed; one by one, each could take 90 s and the last
        # ones ran past the close. Now the legs of all symbols are canceled first and one wait covers them all.
        broker = self.three(cancel_lag=8)
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {t(10, 16): self.fill_all})
        self.assertEqual(sorted(broker.closed), ["AMD", "NVDA", "TSLA"])
        self.assertEqual(broker.positions(), [])
        self.assertTrue(all(s.trades[x]["exit_by"] == "flatten" for x in ("TSLA", "NVDA", "AMD")))
        self.assertLess(clock.now, t(15, 57))
        self.assertEqual(broker.close_all_calls, 0)

    def test_flat_by_closes_anyway_when_qty_available_never_clears(self):
        broker = FakeBroker({"TSLA": TSLA}, cancel_lag=3, broken_qty_available=True)
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {t(10, 16): lambda b, s: b.fill(s.trades["TSLA"]["order_id"], 364.20)})
        self.assertEqual(broker.closed, ["TSLA"])
        self.assertEqual(s.trades["TSLA"]["exit_by"], "flatten")
        self.assertLess(clock.now, t(15, 58))

    def test_close_all_is_the_last_resort_of_a_full_flatten(self):
        broker = self.three(refuse_close=["NVDA"])
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {t(10, 16): self.fill_all})
        self.assertEqual(broker.close_all_calls, 1)
        self.assertEqual(broker.positions(), [])
        self.assertTrue(s.trades["NVDA"]["exit_filled"])
        self.assertEqual(s.trades["NVDA"]["exit_price"], 359.0)
        sells = [r for r in at.read_json(self.paths.broker_log)["orders"] if r.get("side") == "sell"]
        self.assertEqual(sorted(r["symbol"] for r in sells), ["AMD", "NVDA", "TSLA"])
        self.assertIn("close-all", [r for r in sells if r["symbol"] == "NVDA"][0]["note"])

    def test_a_partially_filled_entry_is_closed_at_flat_by(self):
        broker = FakeBroker({"TSLA": TSLA})
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {t(10, 16): lambda b, s: b.fill(s.trades["TSLA"]["order_id"], 364.20, qty=3, partial=True)})
        self.assertEqual(broker.closed, ["TSLA"])
        self.assertEqual(broker.positions(), [])
        self.assertEqual(s.trades["TSLA"]["exit_by"], "flatten")
        fills = [(r["side"], r["qty"]) for r in at.read_json(self.paths.broker_log)["orders"] if r["status"] == "filled"]
        self.assertEqual(fills, [("buy", "3"), ("sell", "3")])
        trades, still_open = journal.trades_from_broker_log(at.read_json(self.paths.broker_log), 0.0)
        self.assertEqual((len(trades), still_open), (1, {}))

    def test_a_leftover_whose_leg_is_still_live_is_released_first(self):
        broker = FakeBroker({"TSLA": TSLA, "AAPL": AAPL})
        broker.pos["CRM"] = [8.0, 232.23]
        orphan = broker._new("CRM", "sell", 8, "stop", "new")   # a stop from a bracket this process never knew
        broker.legs.add(orphan["id"])
        clock = Clock(t(9, 46))
        s = self.run_day(broker, clock, {})
        self.assertIn(orphan["id"], broker.canceled)
        self.assertEqual(broker.closed[0], "CRM")
        self.assertTrue(s.trades["CRM"]["exit_filled"])

    def test_open_risk_counts_entries_that_have_not_filled_yet(self):
        self.cfg["max_daily_loss_usd"] = 60
        at.write_json(self.paths.config, self.cfg)
        broker = self.three()
        clock = Clock(t(9, 46))
        s = at.Session(broker, self.cfg, self.auto, self.paths, True, now_fn=clock, sleep_fn=clock.sleep)
        with redirect_stdout(io.StringIO()):
            s.scan_once(t(10, 15))
        self.assertEqual(len(broker.submitted), 1)
        blocked = [v for v in s.trades.values() if "blocked" in v]
        self.assertEqual(len(blocked), 2)
        self.assertTrue(all(any("daily limit" in r for r in v["blocked"]) for v in blocked))

    def test_stop_file_flattens_and_stops(self):
        broker = FakeBroker({"TSLA": TSLA})
        clock = Clock(t(9, 46))

        def stop(b, s):
            with open(self.paths.stop, "w") as fh:
                fh.write("stop\n")

        s = self.run_day(broker, clock, {t(10, 16): lambda b, s: b.fill(s.trades["TSLA"]["order_id"], 364.20),
                                         t(10, 30): stop})
        self.assertEqual(broker.closed, ["TSLA"])
        self.assertLess(clock.now, t(11, 0))

    def test_restart_does_not_enter_twice(self):
        broker = FakeBroker({"TSLA": TSLA})
        clock = Clock(t(9, 46))
        s = at.Session(broker, self.cfg, self.auto, self.paths, True, now_fn=clock, sleep_fn=clock.sleep)
        with redirect_stdout(io.StringIO()):
            s.scan_once(t(10, 15))
        self.assertEqual(len(broker.submitted), 1)
        s2 = at.Session(broker, self.cfg, self.auto, self.paths, True, now_fn=clock, sleep_fn=clock.sleep)
        with redirect_stdout(io.StringIO()):
            s2.scan_once(t(10, 20))
        self.assertEqual(len(broker.submitted), 1)
        self.assertIn("TSLA", s2.trades)

    def test_trades_per_day_limit_holds_across_symbols(self):
        self.cfg["max_trades_per_day"] = 1
        at.write_json(self.paths.config, self.cfg)
        nvda = [dict(b, t=b["t"]) for b in TSLA]
        broker = FakeBroker({"TSLA": TSLA, "NVDA": nvda})
        self.auto["symbols"] = ["TSLA", "NVDA"]
        clock = Clock(t(9, 46))
        s = at.Session(broker, self.cfg, self.auto, self.paths, True, now_fn=clock, sleep_fn=clock.sleep)
        with redirect_stdout(io.StringIO()):
            s.scan_once(t(10, 15))
        self.assertEqual(len(broker.submitted), 1)
        blocked = [k for k, v in s.trades.items() if "blocked" in v]
        self.assertEqual(len(blocked), 1)

    def test_daemon_runs_the_session_once_a_day(self):
        nxt = dt.datetime(2026, 10, 20, 9, 30, tzinfo=NY)
        self.assertEqual(at.daemon_plan(t(9, 0), False, t(9, 30), self.auto, None), ("sleep", t(9, 31)))
        self.assertEqual(at.daemon_plan(t(9, 31), True, nxt, self.auto, None), ("run", t(16, 5)))
        self.assertEqual(at.daemon_plan(t(11, 30), True, nxt, self.auto, DAY), ("sleep", t(16, 5)))
        self.assertEqual(at.daemon_plan(t(16, 30), False, nxt, self.auto, DAY), ("sleep", nxt.replace(hour=9, minute=31)))
        self.assertEqual(at.daemon_plan(t(11, 30), True, nxt, self.auto, None), ("run", t(16, 5)))   # a restart mid-day

    def test_paper_mismatch_is_refused(self):
        os.environ["ALPACA_PAPER_TRADE"] = "false"
        try:
            with self.assertRaises(at.AutoError):
                at.paper_mode({"paper": True})
        finally:
            os.environ["ALPACA_PAPER_TRADE"] = "true"
        self.assertTrue(at.paper_mode({"paper": True}))

    def test_config_refuses_shorts_options_and_no_stop(self):
        for k in ("allow_short", "allow_options", "allow_crypto"):
            cfg = dict(self.cfg)
            cfg[k] = True
            at.write_json(self.paths.config, cfg)
            with self.assertRaises(at.AutoError):
                at.load_config(self.paths)
        cfg = dict(self.cfg)
        cfg["autotrader"] = {"market_filter": "spy_vibes"}
        at.write_json(self.paths.config, cfg)
        with self.assertRaises(at.AutoError):
            at.load_config(self.paths)
        cfg = dict(self.cfg)
        cfg["autotrader"] = {"trend_filter": "bull_vibes"}
        at.write_json(self.paths.config, cfg)
        with self.assertRaises(at.AutoError):
            at.load_config(self.paths)
        cfg = dict(self.cfg)
        cfg["require_stop"] = False
        at.write_json(self.paths.config, cfg)
        with self.assertRaises(at.AutoError):
            at.load_config(self.paths)


if __name__ == "__main__":
    unittest.main()
