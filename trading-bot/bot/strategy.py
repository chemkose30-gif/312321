"""전략: 나스닥100 200일 이동평균 추세필터 + (선택) 레버리지.

근거로 삼은 공개 자료
- Meb Faber, "A Quantitative Approach to Tactical Asset Allocation" (2007):
  가격이 200일(10개월) 이동평균 위면 보유, 아래면 현금 -> 수익은 비슷하게, 낙폭은 크게 줄임.
- Michael Gayed & Charles Bilello, "Leverage for the Long Run" (2016):
  레버리지 ETF는 추세가 꺾인(변동성 큰) 구간에서 녹아내린다. 200일선 아래에서는 빠지고
  위에서만 레버리지를 쓰면 장기 성과/낙폭이 개선된다.
- GitHub의 여러 오픈소스 봇(예: 이동평균 크로스 기반 Alpaca 봇들)에서 흔히 쓰는 규칙을
  휩소(잦은 들락날락)를 줄이도록 ±밴드(히스테리시스)로 보강.

규칙 (매 거래일 1회, 전일 종가 기준)
- 신호용 지수: QQQ (나스닥100)
- QQQ 종가 > 200일선 x (1+band) 이면 '상승추세' 진입, < 200일선 x (1-band) 면 '하락추세' 진입.
  밴드 안에서는 직전 상태 유지.
- 상승추세: 위험자산(프리셋별 QQQM / QLD / TQQQ) 보유
- 하락추세: 초단기 미국채 ETF(SGOV) 보유 (사실상 현금 + 이자)
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

SIGNAL_TICKER = "QQQ"
SAFE_ASSET = "SGOV"

# 프리셋: 이름 -> 상승추세에서 들고 갈 위험자산
PRESETS = {
    "safe": "QQQM",        # 나스닥100 1배
    "growth": "QLD",       # 나스닥100 2배
    "aggressive": "TQQQ",  # 나스닥100 3배 (백테스트상 MDD -60% 이상 가능)
}

# KIS 주문용 거래소 코드
EXCHANGE = {"QQQM": "NASD", "QLD": "AMEX", "TQQQ": "NASD", "SGOV": "AMEX",
            "QQQ": "NASD", "BIL": "AMEX"}


@dataclass
class Signal:
    trend_up: bool
    close: float
    sma: float
    asof: pd.Timestamp

    def describe(self) -> str:
        gap = self.close / self.sma - 1
        return (f"{self.asof.date()} QQQ {self.close:.2f} / 200일선 {self.sma:.2f} "
                f"({gap:+.1%}) -> {'상승추세' if self.trend_up else '하락추세'}")


def trend_series(close: pd.Series, sma_days: int = 200, band: float = 0.03) -> pd.Series:
    """히스테리시스 추세 상태를 전 구간에 대해 계산 (상태를 저장하지 않아도 재현 가능)."""
    sma = close.rolling(sma_days).mean()
    state = False
    out = np.zeros(len(close), dtype=bool)
    for i, (px, m) in enumerate(zip(close.values, sma.values)):
        if not np.isnan(m):
            if not state and px > m * (1 + band):
                state = True
            elif state and px < m * (1 - band):
                state = False
        out[i] = state
    return pd.Series(out, index=close.index)


def compute_signal(close: pd.Series, sma_days: int = 200, band: float = 0.03) -> Signal:
    close = close.dropna()
    st = trend_series(close, sma_days, band)
    sma = close.rolling(sma_days).mean()
    return Signal(bool(st.iloc[-1]), float(close.iloc[-1]), float(sma.iloc[-1]), close.index[-1])


def target_asset(signal: Signal, preset: str) -> str:
    return PRESETS[preset] if signal.trend_up else SAFE_ASSET
