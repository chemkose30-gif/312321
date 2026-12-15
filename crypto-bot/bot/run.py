"""자동매매 실행기.

    python -m bot.run                 # 페이퍼(가상) 모드로 계속 실행 (4시간봉 마감마다 판단)
    python -m bot.run --once          # 한 번만 판단하고 종료 (cron 등 스케줄러용)
    python -m bot.run --live          # 실거래. config.toml 의 mode="live" + API 키 환경변수 필요

API 키는 절대 파일에 적지 말고 환경변수로:
    export EXCHANGE_API_KEY=...  EXCHANGE_API_SECRET=...
키 권한은 "현물 거래"만 켜고 "출금"은 반드시 끌 것.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from .broker import LiveBroker, PaperBroker
from .config import load_config
from .data import fetch_recent
from .strategy import target_weights

log = logging.getLogger("bot")


class RiskState:
    """최고 잔고, 서킷브레이커 대기, 하드스톱 여부를 파일로 기억."""

    def __init__(self, path: Path):
        self.path = path
        self.s = json.loads(path.read_text()) if path.exists() else {
            "peak": 0.0, "halted": False, "cooldown_until": 0.0}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.s, indent=2))


def make_exchange(cfg: dict, live: bool):
    import ccxt
    params = {"enableRateLimit": True}
    if live:
        key, secret = os.environ.get("EXCHANGE_API_KEY"), os.environ.get("EXCHANGE_API_SECRET")
        if not key or not secret:
            sys.exit("EXCHANGE_API_KEY / EXCHANGE_API_SECRET 환경변수가 필요합니다.")
        params.update(apiKey=key, secret=secret)
        if os.environ.get("EXCHANGE_API_PASSWORD"):  # OKX 등
            params["password"] = os.environ["EXCHANGE_API_PASSWORD"]
    return getattr(ccxt, cfg["trading"]["exchange"])(params)


def log_trade(path: Path, row: dict):
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def step(cfg: dict, exchange, broker, risk: RiskState, workdir: Path):
    tr, rk = cfg["trading"], cfg["risk"]
    symbols = tr["symbols"]
    closes = pd.DataFrame({s: fetch_recent(exchange, s, tr["timeframe"], limit=1000)["close"]
                           for s in symbols}).ffill()
    price = closes.iloc[-1]
    weights = target_weights(closes, cfg["strategy"]).iloc[-1]

    cash, qty = broker.balances(symbols)
    holdings = {s: qty[s] * price[s] for s in symbols}
    equity = cash + sum(holdings.values())
    risk.s["peak"] = max(risk.s["peak"], equity)
    now = time.time()
    log.info("잔고 %.2f %s (현금 %.2f) | 최고 %.2f | 목표비중 %s", equity, tr["quote"], cash,
             risk.s["peak"], {s: round(float(w), 3) for s, w in weights.items()})
    log_trade(workdir / "logs" / "equity.csv",
              {"time": datetime.now(timezone.utc).isoformat(), "equity": round(equity, 2), "cash": round(cash, 2)})

    def liquidate(reason: str):
        log.warning("%s → 전량 매도", reason)
        for s in symbols:
            if qty[s] > 0:
                sold = broker.sell(s, qty[s], price[s])
                log_trade(workdir / "logs" / "trades.csv", {
                    "time": datetime.now(timezone.utc).isoformat(), "symbol": s, "side": "sell",
                    "qty": sold, "price": price[s], "reason": reason})

    if risk.s["halted"]:
        log.warning("하드스톱 상태입니다. 수동 확인 후 state/risk_*.json 의 halted 를 false 로 바꿔야 재개됩니다.")
        risk.save(); return
    if equity <= rk["hard_stop_equity"]:
        liquidate(f"하드스톱: 잔고 {equity:.2f} ≤ {rk['hard_stop_equity']}")
        risk.s["halted"] = True; risk.save(); return
    if now < risk.s["cooldown_until"]:
        log.info("서킷브레이커 대기 중 (%s 까지)",
                 datetime.fromtimestamp(risk.s["cooldown_until"], timezone.utc).isoformat())
        risk.save(); return
    if equity <= risk.s["peak"] * (1 - rk["max_drawdown"]):
        liquidate(f"서킷브레이커: 최고점 대비 -{rk['max_drawdown'] * 100:.0f}%")
        hours = rk["cooldown_bars"] * exchange.parse_timeframe(tr["timeframe"]) / 3600
        risk.s["cooldown_until"] = now + hours * 3600
        cash, _ = broker.balances(symbols)
        risk.s["peak"] = cash
        risk.save(); return

    # 리밸런싱: 매도 먼저(현금 확보) → 매수
    orders = []
    for s in symbols:
        tgt, cur = float(weights[s]) * equity, holdings[s]
        diff = tgt - cur
        if abs(diff) < tr["min_order_usd"]:
            continue
        if tgt > 0 and abs(diff) < tr["rebalance_band"] * equity:
            continue
        orders.append((s, diff, tgt))
    for s, diff, tgt in sorted(orders, key=lambda o: o[1]):
        if diff < 0:
            q = qty[s] if tgt == 0 else min(qty[s], -diff / price[s])
            done = broker.sell(s, q, price[s]); side = "sell"
        else:
            cash, _ = broker.balances(symbols)
            usd = min(diff, cash * 0.995)
            if usd < tr["min_order_usd"]:
                continue
            done = broker.buy(s, usd, price[s]); side = "buy"
        if done:
            log.info("%s %s 수량 %.6f @ %.4f", side.upper(), s, done, price[s])
            log_trade(workdir / "logs" / "trades.csv", {
                "time": datetime.now(timezone.utc).isoformat(), "symbol": s, "side": side,
                "qty": done, "price": price[s], "reason": "rebalance"})
    risk.save()


def seconds_to_next_bar(exchange, timeframe: str, delay: int = 90) -> float:
    tf = exchange.parse_timeframe(timeframe)
    now = time.time()
    return (now // tf + 1) * tf + delay - now


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--live", action="store_true", help="실거래 (config 의 mode 도 live 여야 함)")
    a = ap.parse_args()
    cfg = load_config(a.config)
    workdir = Path(a.config).resolve().parent
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(workdir / "bot.log", encoding="utf-8")])

    live = a.live and cfg["trading"]["mode"] == "live"
    if a.live != (cfg["trading"]["mode"] == "live"):
        sys.exit("실거래하려면 --live 플래그와 config.toml 의 mode=\"live\" 를 둘 다 설정해야 합니다.")
    exchange = make_exchange(cfg, live)
    mode = "live" if live else "paper"
    if live:
        broker = LiveBroker(exchange, cfg["trading"]["quote"])
        log.warning("⚠ 실거래 모드: %s", cfg["trading"]["exchange"])
    else:
        broker = PaperBroker(workdir / "state" / "paper.json", cfg["trading"]["starting_capital"],
                             cfg["trading"]["quote"], cfg["trading"]["fee_rate"])
        log.info("페이퍼(가상) 모드")
    risk = RiskState(workdir / "state" / f"risk_{mode}.json")

    while True:
        try:
            step(cfg, exchange, broker, risk, workdir)
        except Exception:
            log.exception("이번 회차 실패 — 다음 봉에서 재시도")
        if a.once:
            break
        wait = seconds_to_next_bar(exchange, cfg["trading"]["timeframe"])
        log.info("다음 판단까지 %.0f분 대기", wait / 60)
        time.sleep(wait)


if __name__ == "__main__":
    main()
