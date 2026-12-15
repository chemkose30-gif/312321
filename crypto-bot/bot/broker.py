"""주문 실행 계층. PaperBroker(가상) 와 LiveBroker(ccxt 실주문) 가 같은 인터페이스를 가짐."""
from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger("broker")


class PaperBroker:
    def __init__(self, state_path: Path, starting_capital: float, quote: str, fee_rate: float):
        self.path, self.quote, self.fee = state_path, quote, fee_rate
        if state_path.exists():
            self.state = json.loads(state_path.read_text())
        else:
            self.state = {"cash": starting_capital, "qty": {}}
            self.save()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.state, indent=2))

    def balances(self, symbols) -> tuple[float, dict[str, float]]:
        return self.state["cash"], {s: self.state["qty"].get(s, 0.0) for s in symbols}

    def buy(self, symbol: str, usd: float, price: float) -> float:
        usd = min(usd, self.state["cash"] / (1 + self.fee))
        q = usd / price
        self.state["cash"] -= usd * (1 + self.fee)
        self.state["qty"][symbol] = self.state["qty"].get(symbol, 0.0) + q
        self.save()
        return q

    def sell(self, symbol: str, qty: float, price: float) -> float:
        qty = min(qty, self.state["qty"].get(symbol, 0.0))
        self.state["qty"][symbol] = self.state["qty"].get(symbol, 0.0) - qty
        self.state["cash"] += qty * price * (1 - self.fee)
        self.save()
        return qty


class LiveBroker:
    """거래소 실주문. 시장가 주문만 사용, 거래소 정밀도/최소주문 규칙을 지킴."""

    def __init__(self, exchange, quote: str):
        self.ex, self.quote = exchange, quote
        self.ex.load_markets()

    def balances(self, symbols) -> tuple[float, dict[str, float]]:
        bal = self.ex.fetch_balance()
        free = bal.get("free", {})
        cash = float(free.get(self.quote) or 0.0)
        return cash, {s: float(free.get(s.split("/")[0]) or 0.0) for s in symbols}

    def _min_cost(self, symbol) -> float:
        lim = self.ex.market(symbol).get("limits", {}).get("cost", {}) or {}
        return float(lim.get("min") or 0.0)

    def buy(self, symbol: str, usd: float, price: float) -> float:
        if usd < self._min_cost(symbol):
            return 0.0
        amount = float(self.ex.amount_to_precision(symbol, usd / price))
        if amount <= 0:
            return 0.0
        o = self.ex.create_order(symbol, "market", "buy", amount)
        log.info("BUY  %s amount=%s id=%s", symbol, amount, o.get("id"))
        return amount

    def sell(self, symbol: str, qty: float, price: float) -> float:
        amount = float(self.ex.amount_to_precision(symbol, qty))
        if amount <= 0 or amount * price < self._min_cost(symbol):
            return 0.0
        o = self.ex.create_order(symbol, "market", "sell", amount)
        log.info("SELL %s amount=%s id=%s", symbol, amount, o.get("id"))
        return amount
