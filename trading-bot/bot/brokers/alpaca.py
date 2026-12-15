"""Alpaca (미국 브로커, 소수점 주식 지원, 무료 페이퍼 계좌). pip install alpaca-py"""
from __future__ import annotations

import time

from .base import Broker, OrderResult


class AlpacaBroker(Broker):
    name = "alpaca"
    fractional = True

    def __init__(self, cfg):
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.trading.client import TradingClient

        paper = not cfg.live
        self.tc = TradingClient(cfg.alpaca_key, cfg.alpaca_secret, paper=paper)
        self.dc = StockHistoricalDataClient(cfg.alpaca_key, cfg.alpaca_secret)

    def cash(self):
        return float(self.tc.get_account().cash)

    def equity(self):
        return float(self.tc.get_account().equity)

    def positions(self):
        return {p.symbol: float(p.qty) for p in self.tc.get_all_positions()}

    def price(self, symbol):
        from alpaca.data.requests import StockLatestTradeRequest
        r = self.dc.get_stock_latest_trade(StockLatestTradeRequest(symbol_or_symbols=symbol))
        return float(r[symbol].price)

    def order(self, symbol, side, qty, ref_price):
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest
        try:
            o = self.tc.submit_order(MarketOrderRequest(
                symbol=symbol, qty=round(qty, 4),
                side=OrderSide.BUY if side == "buy" else OrderSide.SELL,
                time_in_force=TimeInForce.DAY))
            return OrderResult(symbol, side, qty, ref_price, True, f"주문접수 id={o.id}")
        except Exception as e:  # noqa: BLE001
            return OrderResult(symbol, side, qty, ref_price, False, str(e))

    def wait_settled(self):
        for _ in range(30):
            if not self.tc.get_orders():
                return
            time.sleep(2)
