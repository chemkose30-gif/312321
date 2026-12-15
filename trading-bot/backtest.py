"""라이브 에이전트와 같은 규칙으로 백테스트.

  python backtest.py                         # 3개 프리셋 + 단순 보유 비교 (2008~)
  python backtest.py --start 2001-01-01      # 닷컴버블 붕괴 구간 포함
레버리지 ETF는 상장 전 구간이 없어서 QQQ 일간수익률 x 배수 - 차입비용(단기금리) - 보수 로 합성한다.
"""
from __future__ import annotations

import argparse

import numpy as np
import pandas as pd

from bot.data import history
from bot.strategy import trend_series

FEE = 0.0025       # 편도 수수료 가정
EXPENSE = 0.0095   # 레버리지 ETF 연보수
LEVERAGE = {"safe": 1, "growth": 2, "aggressive": 3}


def stats(equity: pd.Series) -> dict:
    ret = equity.pct_change().dropna()
    years = (equity.index[-1] - equity.index[0]).days / 365.25
    return {
        "최종금액": equity.iloc[-1],
        "연복리": (equity.iloc[-1] / equity.iloc[0]) ** (1 / years) - 1,
        "최대낙폭": (equity / equity.cummax() - 1).min(),
        "샤프": ret.mean() / ret.std() * np.sqrt(252) if ret.std() > 0 else 0.0,
    }


def simulate(qqq_r: pd.Series, cash_r: pd.Series, trend: pd.Series, lev: int,
             capital: float, kill: float | None, use_trend: bool = True) -> pd.Series:
    asset_r = lev * qqq_r - (lev - 1) * cash_r - (EXPENSE / 252 if lev > 1 else 0.002 / 252)
    pos = trend.shift(1).fillna(False).astype(bool) if use_trend else pd.Series(True, index=trend.index)
    eq, halted, prev, out = capital, False, None, []
    for d in qqq_r.index:
        on = bool(pos.loc[d]) and not halted
        if prev is not None and on != prev:
            eq *= 1 - 2 * FEE  # 매도 + 매수
        eq *= 1 + (asset_r.loc[d] if on else cash_r.loc[d])
        if kill and eq < kill and not halted:
            halted = True
            eq *= 1 - FEE
        prev = on
        out.append(eq)
    return pd.Series(out, index=qqq_r.index)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2008-01-01")
    ap.add_argument("--capital", type=float, default=500.0)
    ap.add_argument("--kill", type=float, default=250.0, help="손실한도(USD). 0이면 끔")
    ap.add_argument("--band", type=float, default=0.03)
    a = ap.parse_args()

    p = history(["QQQ", "^IRX"], start="1999-01-01").ffill()
    qqq_r = p["QQQ"].pct_change().fillna(0)
    cash_r = (p["^IRX"] / 100 / 252).shift(1).fillna(0)
    trend = trend_series(p["QQQ"], 200, a.band)
    sl = slice(a.start, None)
    qqq_r, cash_r, trend = qqq_r.loc[sl], cash_r.loc[sl], trend.loc[sl]

    rows, curves = {}, {}
    for name, lev in LEVERAGE.items():
        curves[f"에이전트 {name} ({lev}x+추세)"] = simulate(qqq_r, cash_r, trend, lev, a.capital, a.kill or None)
    for lev in (1, 3):
        curves[f"단순보유 {lev}x (비교용)"] = simulate(qqq_r, cash_r, trend, lev, a.capital, None, use_trend=False)
    for k, c in curves.items():
        rows[k] = stats(c)

    df = pd.DataFrame(rows).T
    fmt = {"최종금액": "${:,.0f}".format, "연복리": "{:+.1%}".format,
           "최대낙폭": "{:.0%}".format, "샤프": "{:.2f}".format}
    print(f"기간 {qqq_r.index[0].date()} ~ {qqq_r.index[-1].date()} | 시작 ${a.capital:,.0f} | "
          f"손실한도 ${a.kill:,.0f} | 수수료 편도 {FEE:.2%}")
    print(df.to_string(formatters=fmt))
    print("\n연도별 수익률")
    for k, c in curves.items():
        y = c.resample("YE").last()
        yr = y.pct_change()
        yr.iloc[0] = y.iloc[0] / a.capital - 1
        print(f"  {k}: " + " ".join(f"{i.year % 100:02d}:{v:+.0%}" for i, v in yr.items()))


if __name__ == "__main__":
    main()
