"""data.binance.vision 공개 아카이브에서 USDT-M 선물 캔들을 받아 CSV 캐시."""
import io, os, zipfile, urllib.request
import pandas as pd

BASE = "https://data.binance.vision/data/futures/um/monthly/klines/{s}/{tf}/{s}-{tf}-{y}-{m:02d}.zip"
COLS = ["open_time", "open", "high", "low", "close", "volume"]


def load(symbol: str, tf: str, start: str, end: str, cache_dir="data") -> pd.DataFrame:
    os.makedirs(cache_dir, exist_ok=True)
    path = f"{cache_dir}/{symbol}-{tf}.csv"
    if os.path.exists(path):
        df = pd.read_csv(path, parse_dates=["time"])
    else:
        frames = []
        for p in pd.period_range(start, end, freq="M"):
            url = BASE.format(s=symbol, tf=tf, y=p.year, m=p.month)
            try:
                raw = urllib.request.urlopen(url, timeout=30).read()
            except Exception:
                continue
            with zipfile.ZipFile(io.BytesIO(raw)) as z:
                txt = z.read(z.namelist()[0]).decode()
            lines = [l for l in txt.splitlines() if l and l[0].isdigit()]  # 헤더 제거
            f = pd.read_csv(io.StringIO("\n".join(lines)), header=None).iloc[:, :6]
            f.columns = COLS
            frames.append(f)
        df = pd.concat(frames, ignore_index=True)
        df["time"] = pd.to_datetime(df["open_time"], unit="ms")
        df = df.drop(columns="open_time").drop_duplicates("time").sort_values("time")
        df.to_csv(path, index=False)
    return df.set_index("time")[["open", "high", "low", "close", "volume"]].astype(float)
