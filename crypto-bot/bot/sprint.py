"""단기 공격형 '스프린트' 봇 — 작은 금액을 선물 레버리지로 짧게 굴려 큰 배수를 노림.

규칙 (한 판 = 한 번의 도전):
  1. 별도 계좌에 stake(기본 100불)만 넣고 시작
  2. 4시간봉 추세 앙상블 방향으로 롱/숏, 현재 잔고 전체 × leverage (복리)
  3. 포지션마다 거래소에 손절(stop) 주문을 함께 걸어 강제청산 전에 먼저 잘라냄
  4. 잔고가 목표(stake × target_multiple)에 닿으면 → 전부 정리하고 종료 (익절)
  5. 잔고가 바닥(stake × floor) 아래로 → 전부 정리하고 종료 (손실 확정, 더 넣지 않음)
  6. 기한(deadline_days)이 지나면 → 전부 정리하고 종료

    python -m bot.sprint --backtest          # 과거 데이터로 이 규칙의 성공/실패 확률 계산
    python -m bot.sprint                     # 페이퍼(가상) 도전 시작
    python -m bot.sprint --live              # 실거래 (config [sprint] mode="live" + API 키)
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from .config import load_config
from .data import fetch_recent, load_cached

log = logging.getLogger("sprint")
EMA_PAIRS = [(20, 80), (50, 200), (100, 400)]


def direction(close: pd.Series) -> pd.Series:
    """+1 롱 / -1 숏. 3개 EMA 쌍의 다수결."""
    votes = sum(np.sign(close.ewm(span=f, adjust=False).mean() - close.ewm(span=s, adjust=False).mean())
                for f, s in EMA_PAIRS)
    return np.sign(votes).replace(0, 1)


# ───────────────────────── 백테스트 ─────────────────────────
def backtest(cfg: dict, cache="data", trials=3000, seed=0):
    sp = cfg["sprint"]
    d = load_cached(sp["backtest_symbol"], "4h", cache)
    o, h, l, c = d.open.values, d.high.values, d.low.values, d.close.values
    dirs = direction(d.close).shift(1).fillna(0).values  # 직전 봉 마감 신호로 이번 봉 시가에 진입
    L, stop = sp["leverage"], sp["stop_pct"]
    fee = sp["fee_rate"] + sp["slippage"]
    fund = sp["funding_per_8h"] / 2  # 4h 봉당 펀딩비 (항상 내는 쪽으로 보수적 가정)
    stake = sp["stake"]; target = stake * sp["target_multiple"]; floor = stake * sp["floor"]
    bars = int(sp["deadline_days"] * 6)
    rng = np.random.default_rng(seed)
    outcomes = []
    for _ in range(trials):
        i = int(rng.integers(500, len(c) - bars - 1))
        eq, pos, entry, result = stake, 0, 0.0, None
        for k in range(i, i + bars):
            want = dirs[k]
            if want != pos:  # 방향 전환: 청산 후 반대로 진입 (시가)
                if pos:
                    eq *= 1 + L * pos * (o[k] / entry - 1) - L * fee
                pos, entry = int(want), o[k]
                eq *= 1 - L * fee
            # 봉 안에서 손절가 도달?
            worst = (l[k] / entry - 1) if pos > 0 else -(h[k] / entry - 1)
            if worst <= -stop:
                eq *= 1 - L * stop - L * fee - L * 0.002  # 손절 시 추가 미끄러짐 0.2%
                pos = 0
                # 손절 후 다음 봉 신호로 재진입
            else:
                best = (h[k] / entry - 1) if pos > 0 else -(l[k] / entry - 1)
                if eq * (1 + L * best) >= target:
                    eq = target * (1 - L * fee); result = "목표달성"; break
            eq *= 1 - L * fund
            if pos:
                mark = eq * (1 + L * pos * (c[k] / entry - 1))
                if mark <= floor:
                    eq = mark * (1 - L * fee); result = "바닥손절"; break
            if eq <= floor:
                result = "바닥손절"; break
        else:
            if pos:
                eq *= 1 + L * pos * (c[i + bars - 1] / entry - 1) - L * fee
            result = "기한종료"
        outcomes.append((result, max(eq, 0)))
    df = pd.DataFrame(outcomes, columns=["결과", "최종잔고"])
    return df


def print_backtest(df: pd.DataFrame, sp: dict):
    print(f"\n[{sp['backtest_symbol']} {sp['leverage']}배, 손절 {sp['stop_pct']*100:.0f}%, "
          f"목표 ×{sp['target_multiple']}, 바닥 {sp['floor']*100:.0f}%, {sp['deadline_days']}일, "
          f"시작 {sp['stake']}불, 시뮬레이션 {len(df)}회]")
    for k in ["목표달성", "기한종료", "바닥손절"]:
        sub = df[df["결과"] == k]
        print(f"  {k}: {len(sub) / len(df) * 100:5.1f}%   (평균 최종잔고 {sub['최종잔고'].mean() if len(sub) else 0:7.1f}불)")
    print(f"  전체 평균 최종잔고: {df['최종잔고'].mean():.1f}불  /  중앙값: {df['최종잔고'].median():.1f}불")
    print(f"  원금보다 늘어난 비율: {(df['최종잔고'] > sp['stake']).mean() * 100:.1f}%")


# ───────────────────────── 실행 (페이퍼 / 실거래) ─────────────────────────
class PaperFutures:
    """가상 선물 계좌. state 파일에 저장."""

    def __init__(self, path: Path, stake: float, fee: float):
        self.path, self.fee = path, fee
        self.s = json.loads(path.read_text()) if path.exists() else {
            "wallet": stake, "pos": 0, "qty": 0.0, "entry": 0.0, "stop": None}
        self.save()

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.s, indent=2))

    def equity(self, price):
        s = self.s
        return s["wallet"] + (s["pos"] * s["qty"] * (price - s["entry"]) if s["pos"] else 0.0)

    def position(self):
        return self.s["pos"]

    def check_stop(self, high, low):
        s = self.s
        if s["pos"] and s["stop"] and ((s["pos"] > 0 and low <= s["stop"]) or (s["pos"] < 0 and high >= s["stop"])):
            log.warning("가상 손절 체결 @ %.2f", s["stop"])
            self.close(s["stop"])

    def close(self, price):
        s = self.s
        if s["pos"]:
            s["wallet"] += s["pos"] * s["qty"] * (price - s["entry"]) - s["qty"] * price * self.fee
        s.update(pos=0, qty=0.0, entry=0.0, stop=None)
        self.save()

    def open(self, side, price, leverage, stop_pct):
        s = self.s
        notional = s["wallet"] * leverage
        s["qty"] = notional / price
        s["wallet"] -= notional * self.fee
        s["pos"], s["entry"] = side, price
        s["stop"] = price * (1 - side * stop_pct)
        self.save()


class LiveFutures:
    """ccxt USDT-M 무기한 선물. 격리마진, 손절은 거래소 서버에 reduceOnly 스탑 주문으로 걸어둠."""

    def __init__(self, ex, symbol, leverage):
        self.ex, self.sym, self.L = ex, symbol, leverage
        ex.load_markets()
        try:
            ex.set_margin_mode("isolated", symbol)
        except Exception as e:  # 이미 설정된 경우 등
            log.info("margin mode: %s", e)
        ex.set_leverage(leverage, symbol)

    def _pos(self):
        for p in self.ex.fetch_positions([self.sym]):
            amt = float(p.get("contracts") or 0)
            if amt:
                return (1 if p["side"] == "long" else -1), amt, float(p.get("unrealizedPnl") or 0)
        return 0, 0.0, 0.0

    def equity(self, price):
        bal = self.ex.fetch_balance()
        wallet = float(bal["total"].get("USDT") or 0)
        return wallet + self._pos()[2]

    def position(self):
        return self._pos()[0]

    def check_stop(self, high, low):
        pass  # 거래소가 서버에서 처리

    def close(self, price):
        self.ex.cancel_all_orders(self.sym)
        side, amt, _ = self._pos()
        if side:
            self.ex.create_order(self.sym, "market", "sell" if side > 0 else "buy", amt,
                                 params={"reduceOnly": True})
            log.info("포지션 청산 %s %s", self.sym, amt)

    def open(self, side, price, leverage, stop_pct):
        bal = self.ex.fetch_balance()
        free = float(bal["free"].get("USDT") or 0)
        amt = float(self.ex.amount_to_precision(self.sym, free * leverage * 0.97 / price))
        self.ex.create_order(self.sym, "market", "buy" if side > 0 else "sell", amt)
        stop_price = float(self.ex.price_to_precision(self.sym, price * (1 - side * stop_pct)))
        self.ex.create_order(self.sym, "market", "sell" if side > 0 else "buy", amt,
                             params={"stopLossPrice": stop_price, "reduceOnly": True})
        log.info("진입 %s %s 수량 %s, 손절 %s", "롱" if side > 0 else "숏", self.sym, amt, stop_price)


def run(cfg: dict, live: bool, workdir: Path):
    import ccxt
    sp = cfg["sprint"]
    params = {"enableRateLimit": True}
    if live:
        key, sec = os.environ.get("SPRINT_API_KEY"), os.environ.get("SPRINT_API_SECRET")
        if not key or not sec:
            sys.exit("SPRINT_API_KEY / SPRINT_API_SECRET 환경변수가 필요합니다 (안전형 봇과 다른 서브계정 키).")
        params.update(apiKey=key, secret=sec)
    ex = getattr(ccxt, sp["exchange"])(params)
    sym = sp["symbol"]
    state_path = workdir / "state" / f"sprint_{'live' if live else 'paper'}.json"
    meta_path = workdir / "state" / f"sprint_meta_{'live' if live else 'paper'}.json"
    acct = LiveFutures(ex, sym, sp["leverage"]) if live else PaperFutures(state_path, sp["stake"], sp["fee_rate"])
    meta = json.loads(meta_path.read_text()) if meta_path.exists() else {
        "started": time.time(), "finished": None, "last_bar": None}
    if meta["finished"]:
        sys.exit(f"이번 도전은 이미 끝났습니다: {meta['finished']}. 새로 하려면 {meta_path} 를 지우세요.")
    stake = sp["stake"]; target = stake * sp["target_multiple"]; floor = stake * sp["floor"]
    deadline = meta["started"] + sp["deadline_days"] * 86400
    log.info("스프린트 시작/재개: %s %s배, 목표 %.0f불, 바닥 %.0f불, 마감 %s", sym, sp["leverage"], target, floor,
             datetime.fromtimestamp(deadline, timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))

    def finish(reason, price):
        acct.close(price)
        meta["finished"] = f"{reason} (최종 {acct.equity(price):.2f}불, {datetime.fromtimestamp(time.time(), timezone.utc):%Y-%m-%d %H:%M} UTC)"
        meta_path.write_text(json.dumps(meta, indent=2))
        log.warning("도전 종료 → %s", meta["finished"])

    while True:
        try:
            bars = fetch_recent(ex, sym, "4h", limit=1000)
            last = ex.fetch_ohlcv(sym, "5m", limit=2)[-1]
            price, hi, lo = last[4], last[2], last[3]
            acct.check_stop(hi, lo)
            eq = acct.equity(price)
            log.info("잔고 %.2f불 | 포지션 %s | 가격 %.2f", eq, acct.position(), price)
            if eq >= target:
                return finish("목표달성", price)
            if eq <= floor:
                return finish("바닥손절", price)
            if time.time() >= deadline:
                return finish("기한종료", price)
            bar_id = str(bars.index[-1])
            want = int(direction(bars.close).iloc[-1])
            if bar_id != meta["last_bar"]:  # 4시간봉 마감마다만 판단 (손절 후 재진입도 다음 봉에서)
                if acct.position() != want:
                    if acct.position():
                        acct.close(price)
                    acct.open(want, price, sp["leverage"], sp["stop_pct"])
                    log.info("방향 %s 로 진입 @ %.2f", "롱" if want > 0 else "숏", price)
                meta["last_bar"] = bar_id
                meta_path.parent.mkdir(parents=True, exist_ok=True)
                meta_path.write_text(json.dumps(meta, indent=2))
        except Exception:
            log.exception("이번 확인 실패 — 1분 뒤 재시도")
            time.sleep(60); continue
        time.sleep(sp["check_seconds"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--backtest", action="store_true")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--cache", default="data")
    a = ap.parse_args()
    cfg = load_config(a.config)
    workdir = Path(a.config).resolve().parent
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(workdir / "sprint.log", encoding="utf-8")])
    if a.backtest:
        print_backtest(backtest(cfg, a.cache), cfg["sprint"])
        return
    if a.live != (cfg["sprint"]["mode"] == "live"):
        sys.exit("실거래하려면 --live 와 config [sprint] mode=\"live\" 를 둘 다 설정해야 합니다.")
    run(cfg, a.live, workdir)


if __name__ == "__main__":
    main()
