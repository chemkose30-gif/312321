"""전략: 다중 코인 추세추종 앙상블 + 변동성 타기팅 (현물 롱 전용, 레버리지 없음)

아이디어 출처(공개 자료/깃허브에서 널리 쓰이는 방식들):
- 이동평균 크로스 추세추종 (freqtrade-strategies, jesse 예제 등에 흔한 EMA 크로스)
- 여러 기간 신호를 평균내는 앙상블 → 특정 파라미터에 과적합되는 위험 감소
  (AQR "Time Series Momentum" 계열 연구에서 쓰는 방식)
- 변동성 타기팅: 코인의 변동성이 클수록 비중을 줄여 큰 손실 구간을 완화

각 코인 비중 = (추세 신호 0~1) × min(1, 목표변동성 / 실현변동성) / 코인 개수
→ 비중 합계는 항상 100% 이하, 나머지는 USDT 현금으로 보유.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

BARS_PER_YEAR = 6 * 365  # 4시간봉 기준

DEFAULT_PARAMS = {
    "ema_pairs": [(20, 80), (50, 200), (100, 400)],
    "vol_lookback": 180,      # 봉 개수 (4h × 180 = 30일)
    "target_vol": 0.6,        # 코인별 목표 연변동성 60%
    "max_weight": 0.35,       # 코인 하나당 최대 비중
}


def trend_signal(close: pd.Series, ema_pairs) -> pd.Series:
    sig = [(close.ewm(span=f, adjust=False).mean() > close.ewm(span=s, adjust=False).mean()).astype(float)
           for f, s in ema_pairs]
    return sum(sig) / len(sig)


def target_weights(closes: pd.DataFrame, params: dict | None = None) -> pd.DataFrame:
    """closes: 컬럼=심볼, 인덱스=시간인 종가 표. 각 시점의 목표 비중 표를 반환."""
    p = {**DEFAULT_PARAMS, **(params or {})}
    n = closes.shape[1]
    out = {}
    for sym in closes.columns:
        c = closes[sym].dropna()
        sig = trend_signal(c, p["ema_pairs"])
        vol = c.pct_change().rolling(p["vol_lookback"]).std() * np.sqrt(BARS_PER_YEAR)
        scale = (p["target_vol"] / vol).clip(upper=1.0)
        w = (sig * scale / n).clip(upper=p["max_weight"])
        # 충분한 데이터(가장 긴 EMA)가 쌓이기 전에는 진입하지 않음
        warmup = max(s for _, s in p["ema_pairs"])
        w.iloc[:warmup] = 0.0
        out[sym] = w
    return pd.DataFrame(out).reindex(closes.index).fillna(0.0)
