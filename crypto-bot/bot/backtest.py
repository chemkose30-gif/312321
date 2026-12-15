"""백테스트: 실거래 루프와 같은 규칙(리밸런싱 밴드, 최소 주문금액, 수수료, 킬스위치)으로 시뮬레이션.

사용법:
    python -m bot.backtest                       # config.toml 설정으로 2020~현재
    python -m bot.backtest --start 2024-01-01    # 기간 지정
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

from .config import load_config
from .data import download
from .strategy import BARS_PER_YEAR, target_weights


def simulate(closes: pd.DataFrame, cfg: dict, start=None, end=None) -> tuple[pd.Series, pd.DataFrame]:
    weights = target_weights(closes, cfg["strategy"])
    if start or end:
        closes = closes.loc[start:end]
        weights = weights.loc[start:end]
    fee = cfg["trading"]["fee_rate"] + cfg["backtest"]["slippage"]
    band = cfg["trading"]["rebalance_band"]
    min_order = cfg["trading"]["min_order_usd"]
    risk = cfg["risk"]

    cash = float(cfg["trading"]["starting_capital"])
    qty = pd.Series(0.0, index=closes.columns)
    peak = cash
    halted = False          # 하드스톱: 영구 중단
    cooldown = 0            # 낙폭 서킷브레이커: 일정 기간 현금 대기 후 재개
    equity_curve, trades = [], []
    prev_w = None
    for t, price in closes.iterrows():
        price = price.fillna(0.0)
        equity = cash + float((qty * price).sum())
        peak = max(peak, equity)
        hard = equity <= risk["hard_stop_equity"]
        breaker = equity <= peak * (1 - risk["max_drawdown"])
        if not halted and cooldown == 0 and (hard or breaker):
            for s in qty.index[qty > 0]:
                cash += qty[s] * price[s] * (1 - fee); trades.append((t, s, -qty[s] * price[s]))
            qty[:] = 0.0
            equity = cash
            if hard:
                halted = True
            else:
                cooldown = risk["cooldown_bars"]
                peak = equity  # 재개 후 낙폭은 새 기준점부터 계산
        equity_curve.append((t, equity))
        if cooldown > 0:
            cooldown -= 1
            continue
        # 이번 봉 종가로 신호 계산 → 같은 종가에 체결(실거래에서는 다음 봉 시가 ≈ 직전 종가)
        if halted or prev_w is None:
            prev_w = weights.loc[t]
            continue
        w = weights.loc[t]
        for s in closes.columns:
            if price[s] <= 0:
                continue
            cur_val = qty[s] * price[s]
            tgt_val = w[s] * equity
            diff = tgt_val - cur_val
            # 밴드: 목표 0으로 가는 전량청산은 항상 실행, 그 외엔 밴드 이상 차이날 때만
            if abs(diff) < min_order or (abs(diff) < band * equity and tgt_val > 0):
                continue
            if diff > 0:
                diff = min(diff, cash / (1 + fee))
                if diff < min_order:
                    continue
                qty[s] += diff / price[s]; cash -= diff * (1 + fee)
            else:
                sell = min(-diff, cur_val)
                qty[s] -= sell / price[s]; cash += sell * (1 - fee)
                if tgt_val == 0:
                    qty[s] = 0.0
            trades.append((t, s, diff))
        prev_w = w
    eq = pd.Series(dict(equity_curve))
    return eq, pd.DataFrame(trades, columns=["time", "symbol", "usd"])


def summarize(eq: pd.Series) -> dict:
    r = eq.pct_change().dropna()
    years = max((eq.index[-1] - eq.index[0]).days / 365, 1e-9)
    return {
        "시작": round(eq.iloc[0], 2),
        "최종": round(eq.iloc[-1], 2),
        "배수": round(eq.iloc[-1] / eq.iloc[0], 2),
        "연수익률(CAGR)": f"{((eq.iloc[-1] / eq.iloc[0]) ** (1 / years) - 1) * 100:.1f}%",
        "최대낙폭(MDD)": f"{(eq / eq.cummax() - 1).min() * 100:.1f}%",
        "샤프": round(r.mean() / r.std() * np.sqrt(BARS_PER_YEAR), 2) if r.std() > 0 else 0,
    }


def load_closes(cfg: dict, cache_dir="data") -> pd.DataFrame:
    tf = cfg["trading"]["timeframe"]
    start_y, end_y = cfg["backtest"]["start_year"], pd.Timestamp.now("UTC").year
    closes = {}
    for sym in cfg["trading"]["symbols"]:
        bsym = sym.replace("/", "")
        closes[sym] = download(bsym, tf, start_y, end_y, cache_dir)["close"]
    return pd.DataFrame(closes).sort_index()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--start"); ap.add_argument("--end")
    ap.add_argument("--cache", default="data")
    a = ap.parse_args()
    cfg = load_config(a.config)
    closes = load_closes(cfg, a.cache)
    eq, trades = simulate(closes, cfg, a.start, a.end)
    print("=== 전략 ===")
    for k, v in summarize(eq).items():
        print(f"{k:>14}: {v}")
    print(f"{'거래 횟수':>14}: {len(trades)}")
    bh = closes.loc[eq.index[0]:eq.index[-1]].ffill()
    bh = (bh / bh.bfill().iloc[0]).mean(axis=1) * eq.iloc[0]
    print("=== 비교: 같은 코인 균등 단순보유 ===")
    for k, v in summarize(bh.dropna()).items():
        print(f"{k:>14}: {v}")
    print("=== 연도별 수익률 (전략 / 단순보유) ===")
    for y in sorted(set(eq.index.year)):
        e, b = eq[eq.index.year == y], bh[bh.index.year == y].dropna()
        print(f"  {y}: {(e.iloc[-1] / e.iloc[0] - 1) * 100:7.1f}%  /  {(b.iloc[-1] / b.iloc[0] - 1) * 100:7.1f}%")


if __name__ == "__main__":
    main()
