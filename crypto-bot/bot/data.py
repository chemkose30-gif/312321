"""시세 데이터 로딩.

- 백테스트: Binance 공개 데이터 덤프(data.binance.vision)의 월별 zip을 내려받아 사용
- 실거래/페이퍼: ccxt 로 거래소에서 최근 캔들을 받아옴
"""
from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen

import pandas as pd

COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time",
        "qv", "trades", "tbb", "tbq", "ignore"]
BASE = "https://data.binance.vision/data/spot/monthly/klines"


def _read_zip(raw: bytes) -> pd.DataFrame:
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        with z.open(z.namelist()[0]) as f:
            df = pd.read_csv(f, header=None, names=COLS)
    if not str(df.iloc[0, 0]).isdigit():  # 헤더가 있는 파일
        df = df.iloc[1:].astype({"open_time": "int64"})
    return df


def download(symbol: str, timeframe: str, start_year: int, end_year: int,
             cache_dir: str | Path = "data") -> pd.DataFrame:
    """symbol 예: 'BTCUSDT'. 캐시 폴더에 zip을 보관하고 DataFrame 반환."""
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    frames = []
    for y in range(start_year, end_year + 1):
        for m in range(1, 13):
            name = f"{symbol}-{timeframe}-{y}-{m:02d}.zip"
            p = cache / name
            if not p.exists():
                try:
                    with urlopen(f"{BASE}/{symbol}/{timeframe}/{name}", timeout=30) as r:
                        p.write_bytes(r.read())
                except HTTPError:
                    continue  # 아직 없는 달
            frames.append(_read_zip(p.read_bytes()))
    if not frames:
        raise RuntimeError(f"{symbol} {timeframe} 데이터를 찾지 못했습니다")
    return _normalize(pd.concat(frames))


def load_cached(symbol: str, timeframe: str, cache_dir: str | Path = "data") -> pd.DataFrame:
    frames = [_read_zip(p.read_bytes())
              for p in sorted(Path(cache_dir).glob(f"{symbol}-{timeframe}-*.zip"))]
    return _normalize(pd.concat(frames))


def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    t = df["open_time"].astype("int64")
    # 2025년부터 바이낸스 덤프는 마이크로초 단위
    t = t.where(t < 10**14, t // 1000)
    out = pd.DataFrame({
        "open": df["open"].astype(float).values,
        "high": df["high"].astype(float).values,
        "low": df["low"].astype(float).values,
        "close": df["close"].astype(float).values,
        "volume": df["volume"].astype(float).values,
    }, index=pd.to_datetime(t.values, unit="ms", utc=True))
    out = out[~out.index.duplicated()].sort_index()
    return out


def fetch_recent(exchange, symbol: str, timeframe: str, limit: int = 500) -> pd.DataFrame:
    """ccxt 거래소 객체에서 최근 캔들 (마지막 미완성 캔들은 제거)."""
    rows = exchange.fetch_ohlcv(symbol, timeframe, limit=limit)
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df.index = pd.to_datetime(df["ts"], unit="ms", utc=True)
    df = df.drop(columns="ts")
    tf_ms = exchange.parse_timeframe(timeframe) * 1000
    if rows and rows[-1][0] + tf_ms > time.time() * 1000:
        df = df.iloc[:-1]
    return df
