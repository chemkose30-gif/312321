import math
from types import SimpleNamespace

import pandas as pd

from bot.agent import make_plan
from bot.brokers.base import Broker, OrderResult
from bot.strategy import Signal, trend_series

PX = {"QLD": 67.25, "QQQM": 260.2, "TQQQ": 44.0, "SGOV": 100.5}


class FakeBroker(Broker):
    name = "fake"

    def __init__(self, cash, pos, fractional=False):
        self._cash, self._pos, self.fractional = cash, dict(pos), fractional

    def cash(self): return self._cash
    def positions(self): return dict(self._pos)
    def price(self, s): return PX[s]
    def order(self, s, side, q, p): return OrderResult(s, side, q, p, True)


def cfg(**kw):
    base = dict(preset="growth", kill_switch_usd=250, cash_reserve=0.01, rebalance_tolerance=0.10)
    base.update(kw)
    return SimpleNamespace(**base)


UP = Signal(True, 700, 650, pd.Timestamp("2026-01-02"))
DOWN = Signal(False, 600, 650, pd.Timestamp("2026-01-02"))


def test_uptrend_buys_risk_asset_whole_shares():
    p = make_plan(cfg(), FakeBroker(500, {}), UP)
    assert p.target == "QLD" and p.buys[0] == "QLD"
    assert p.desired["QLD"] == math.floor(500 * 0.99 / (67.25 * 1.004))
    assert p.desired["QLD"] * 67.25 <= 500


def test_downtrend_sells_risk_asset_into_sgov():
    p = make_plan(cfg(), FakeBroker(10, {"QLD": 7}), DOWN)
    assert p.target == "SGOV"
    assert ("QLD", 7) in p.sells and "SGOV" in p.buys


def test_kill_switch_overrides_uptrend():
    p = make_plan(cfg(kill_switch_usd=600), FakeBroker(10, {"QLD": 7}), UP)
    assert p.halted and p.target == "SGOV" and ("QLD", 7) in p.sells


def test_no_churn_when_already_on_target():
    p = make_plan(cfg(), FakeBroker(30, {"QLD": 7}), UP)
    assert not p.sells and not p.buys


def test_unmanaged_positions_untouched():
    p = make_plan(cfg(), FakeBroker(500, {"AAPL": 3}), UP)
    assert all(s != "AAPL" for s, _ in p.sells)


def test_trend_hysteresis():
    s = pd.Series([100.0] * 200 + [104.0, 102.0, 98.0, 96.0])
    t = trend_series(s, 200, 0.03)
    assert list(t.iloc[-4:]) == [True, True, True, False]
