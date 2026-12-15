from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """의존성 없이 .env 를 읽는다 (이미 설정된 환경변수가 우선)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _bool(v: str | None) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "y", "on")


@dataclass
class Config:
    broker: str
    live: bool
    preset: str
    initial_capital: float
    kill_switch_usd: float
    sma_days: int
    band: float
    rebalance_tolerance: float
    cash_reserve: float
    state_dir: str
    kis_appkey: str
    kis_appsecret: str
    kis_account: str
    alpaca_key: str
    alpaca_secret: str
    telegram_token: str
    telegram_chat_id: str

    @classmethod
    def from_env(cls) -> "Config":
        load_dotenv()
        e = os.environ.get
        cfg = cls(
            broker=e("BROKER", "sim").lower(),
            live=_bool(e("LIVE", "false")),
            preset=e("PRESET", "growth").lower(),
            initial_capital=float(e("INITIAL_CAPITAL", "500")),
            kill_switch_usd=float(e("KILL_SWITCH_USD", "250")),
            sma_days=int(e("SMA_DAYS", "200")),
            band=float(e("BAND", "0.03")),
            rebalance_tolerance=float(e("REBALANCE_TOLERANCE", "0.10")),
            cash_reserve=float(e("CASH_RESERVE", "0.01")),
            state_dir=e("STATE_DIR", str(ROOT / "state")),
            kis_appkey=e("KIS_APPKEY", ""), kis_appsecret=e("KIS_APPSECRET", ""),
            kis_account=e("KIS_ACCOUNT", ""),
            alpaca_key=e("ALPACA_KEY", ""), alpaca_secret=e("ALPACA_SECRET", ""),
            telegram_token=e("TELEGRAM_BOT_TOKEN", ""), telegram_chat_id=e("TELEGRAM_CHAT_ID", ""),
        )
        from .strategy import PRESETS
        if cfg.preset not in PRESETS:
            raise ValueError(f"PRESET 은 {list(PRESETS)} 중 하나여야 합니다.")
        if cfg.live and cfg.broker == "sim":
            raise ValueError("sim 브로커는 실거래가 아닙니다. LIVE=false 로 두세요.")
        return cfg
