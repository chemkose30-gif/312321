from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class OrderResult:
    symbol: str
    side: str
    qty: float
    price: float
    ok: bool
    message: str = ""


class Broker(ABC):
    name = "base"
    fractional = False  # 소수점 주문 가능 여부

    @abstractmethod
    def cash(self) -> float:
        """주문 가능한 USD."""

    @abstractmethod
    def positions(self) -> dict[str, float]:
        """티커 -> 보유수량."""

    @abstractmethod
    def price(self, symbol: str) -> float:
        """현재가(USD)."""

    @abstractmethod
    def order(self, symbol: str, side: str, qty: float, ref_price: float) -> OrderResult:
        """side: 'buy' | 'sell'."""

    def wait_settled(self) -> None:
        """매도 후 매수 전에 체결을 기다릴 필요가 있으면 구현."""

    def equity(self) -> float:
        return self.cash() + sum(q * self.price(s) for s, q in self.positions().items() if q)
