"""백테스트와 실거래가 똑같이 쓰는 순수 전략 로직.

출처/참고: 터틀 트레이딩(돈치안 돌파), freqtrade·jesse 등 GitHub 오픈소스 전략에서
흔히 쓰이는 'EMA 추세필터 + ATR 샹들리에 스탑' 조합을 단순화한 것.
"""
import numpy as np
import pandas as pd

from .config import Config


def add_indicators(df: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    df = df.copy()
    df["ema_f"] = df["close"].ewm(span=cfg.ema_fast, adjust=False).mean()
    df["ema_s"] = df["close"].ewm(span=cfg.ema_slow, adjust=False).mean()
    # 현재 봉은 제외한 직전 N봉 채널 (미래 참조 방지)
    df["dc_hi"] = df["high"].rolling(cfg.entry_lookback).max().shift(1)
    df["dc_lo"] = df["low"].rolling(cfg.entry_lookback).min().shift(1)
    prev_close = df["close"].shift(1)
    tr = np.maximum(df["high"] - df["low"],
                    np.maximum((df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()))
    df["atr"] = tr.ewm(alpha=1 / cfg.atr_period, adjust=False).mean()
    df["warm"] = np.arange(len(df)) >= cfg.ema_slow
    return df


def entry_signal(row) -> int:
    """종가 확정된 봉 기준. +1 롱, -1 숏, 0 없음. 다음 봉 시가에 진입."""
    if not row["warm"] or np.isnan(row["dc_hi"]):
        return 0
    if row["close"] > row["dc_hi"] and row["ema_f"] > row["ema_s"]:
        return 1
    if row["close"] < row["dc_lo"] and row["ema_f"] < row["ema_s"]:
        return -1
    return 0


def initial_stop(side: int, entry: float, atr: float, cfg: Config) -> float:
    return entry - side * cfg.init_stop_atr * atr


def trail_stop(pos: dict, row, cfg: Config) -> float:
    """종가 확정 후 스탑을 유리한 방향으로만 이동."""
    side = pos["side"]
    if side == 1:
        pos["best"] = max(pos["best"], row["close"])
        cand = pos["best"] - cfg.trail_stop_atr * row["atr"]
        return max(pos["stop"], cand)
    pos["best"] = min(pos["best"], row["close"])
    cand = pos["best"] + cfg.trail_stop_atr * row["atr"]
    return min(pos["stop"], cand)


def position_size(equity: float, entry: float, stop: float, open_notional: float,
                  cfg: Config, symbol: str) -> float:
    """손절 시 손실 = equity*risk 가 되도록 수량 계산, 레버리지 상한 적용."""
    dist = abs(entry - stop)
    if dist <= 0:
        return 0.0
    qty = equity * cfg.risk_per_trade / dist
    room = equity * cfg.max_leverage - open_notional
    qty = min(qty, max(room, 0) / entry)
    if qty * entry < cfg.min_notional.get(symbol, 5.0):
        return 0.0
    return qty
