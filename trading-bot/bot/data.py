from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

NY = ZoneInfo("America/New_York")


def history(tickers: list[str], start: str = "2000-01-01", end: str | None = None) -> pd.DataFrame:
    """수정 종가(배당 반영) DataFrame: 날짜 x 티커."""
    df = yf.download(sorted(set(tickers)), start=start, end=end, auto_adjust=True,
                     progress=False, threads=True)["Close"]
    if isinstance(df, pd.Series):
        df = df.to_frame(tickers[0])
    return df.dropna(how="all")


def completed_closes(ticker: str, years: int = 3) -> pd.Series:
    """장중이면 아직 끝나지 않은 오늘 봉을 빼고, 확정된 일봉 종가만 돌려준다."""
    s = history([ticker], start=f"{datetime.now(NY).year - years}-01-01")[ticker].dropna()
    now = datetime.now(NY)
    if len(s) and s.index[-1].date() == now.date() and now.hour < 16:
        s = s.iloc[:-1]
    return s


def last_price(ticker: str) -> float:
    df = yf.download(ticker, period="5d", interval="1d", auto_adjust=False, progress=False)["Close"]
    if isinstance(df, pd.DataFrame):
        df = df[ticker]
    return float(df.dropna().iloc[-1])


def us_market_open(now: datetime | None = None) -> bool:
    """정규장(09:30~16:00 ET, 평일) 여부. 공휴일은 브로커가 주문을 거부하는 것으로 처리."""
    now = (now or datetime.now(NY)).astimezone(NY)
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return 9 * 60 + 30 <= minutes < 16 * 60
