"""로컬 가상 계좌. 실제 시세(yfinance)로 체결을 흉내내고 state/sim_account.json 에 저장."""
from __future__ import annotations

import json
from pathlib import Path

from ..data import last_price
from .base import Broker, OrderResult


class SimBroker(Broker):
    name = "sim"
    fractional = False
    FEE = 0.0025
    SLIPPAGE = 0.001

    def __init__(self, cfg):
        self.path = Path(cfg.state_dir) / "sim_account.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            self.acct = json.loads(self.path.read_text())
        else:
            self.acct = {"cash": cfg.initial_capital, "positions": {}}
            self._save()
        self._px: dict[str, float] = {}

    def _save(self):
        self.path.write_text(json.dumps(self.acct, indent=2))

    def cash(self):
        return float(self.acct["cash"])

    def positions(self):
        return {k: float(v) for k, v in self.acct["positions"].items() if v}

    def price(self, symbol):
        if symbol not in self._px:
            self._px[symbol] = last_price(symbol)
        return self._px[symbol]

    def order(self, symbol, side, qty, ref_price):
        px = self.price(symbol) * (1 + self.SLIPPAGE if side == "buy" else 1 - self.SLIPPAGE)
        gross = qty * px
        fee = gross * self.FEE
        pos = self.acct["positions"]
        if side == "buy":
            if gross + fee > self.acct["cash"] + 1e-9:
                return OrderResult(symbol, side, qty, px, False, "현금 부족")
            self.acct["cash"] -= gross + fee
            pos[symbol] = pos.get(symbol, 0) + qty
        else:
            if pos.get(symbol, 0) < qty - 1e-9:
                return OrderResult(symbol, side, qty, px, False, "보유수량 부족")
            self.acct["cash"] += gross - fee
            pos[symbol] = pos.get(symbol, 0) - qty
            if pos[symbol] <= 1e-9:
                pos.pop(symbol)
        self._save()
        return OrderResult(symbol, side, qty, px, True, f"가상체결 (수수료 ${fee:.2f})")
