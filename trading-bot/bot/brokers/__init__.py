from __future__ import annotations

from .base import Broker


def make_broker(cfg) -> Broker:
    if cfg.broker == "sim":
        from .sim import SimBroker
        return SimBroker(cfg)
    if cfg.broker == "kis":
        from .kis import KISBroker
        return KISBroker(cfg)
    if cfg.broker == "alpaca":
        from .alpaca import AlpacaBroker
        return AlpacaBroker(cfg)
    raise ValueError(f"알 수 없는 BROKER: {cfg.broker} (sim | kis | alpaca)")
