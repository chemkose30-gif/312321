"""모든 설정값. 숫자를 바꾸기 전에 반드시 backtest 로 다시 확인할 것."""
from dataclasses import dataclass, field


@dataclass
class Config:
    # ---- 시장 ----
    symbols: list = field(default_factory=lambda: ["BTCUSDT", "ETHUSDT"])
    timeframe: str = "4h"

    # ---- 전략 (추세추종: 돈치안 돌파 + EMA 추세필터 + ATR 트레일링 스탑) ----
    ema_fast: int = 50
    ema_slow: int = 200
    entry_lookback: int = 20      # N봉 최고가 돌파 시 롱 / 최저가 이탈 시 숏
    atr_period: int = 14
    init_stop_atr: float = 2.0    # 진입 시 손절 = 진입가 ∓ 2 ATR
    trail_stop_atr: float = 3.0   # 이후 (최고/최저 종가) ∓ 3 ATR 로 따라감

    # ---- 리스크 관리 (가장 중요) ----
    starting_equity: float = 500.0
    risk_per_trade: float = 0.02  # 1회 손절 시 잃는 돈 = 자산의 2%
    max_leverage: float = 3.0     # 전체 포지션 명목가치 ≤ 자산 × 3
    kill_switch_drawdown: float = 0.40   # 시작 자산 대비 -40% 면 전부 청산 후 영구 정지
    daily_loss_limit: float = 0.06       # 하루 -6% 면 그날은 신규 진입 금지

    # ---- 비용 (보수적으로) ----
    taker_fee: float = 0.0005     # 0.05%
    slippage: float = 0.0005      # 0.05%
    funding_per_8h: float = 0.0001  # 0.01% / 8h, 방향 무관하게 항상 지불한다고 가정

    # ---- 거래소 최소 주문 명목가치 (USDT) ----
    min_notional: dict = field(default_factory=lambda: {"BTCUSDT": 100.0, "ETHUSDT": 20.0})
