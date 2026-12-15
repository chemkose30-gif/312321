"""해외주식 자동매매 에이전트 실행기.

  python run.py              # 한 사이클 실행 (하루 1회, 미국장 중에 cron 으로 돌리기)
  python run.py --dry-run    # 주문 없이 계획만 출력
  python run.py status       # 신호/잔고만 확인
  python run.py backtest     # 백테스트 (backtest.py 와 동일)
"""
from __future__ import annotations

import argparse
import sys

from bot.config import Config


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "status", "backtest"])
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="장 시간 체크 무시")
    a, rest = ap.parse_known_args()

    if a.cmd == "backtest":
        import backtest
        sys.argv = [sys.argv[0], *rest]
        return backtest.main()

    cfg = Config.from_env()
    if cfg.live:
        print("⚠️  LIVE=true: 실제 돈으로 주문합니다.")
    from bot.agent import run_cycle
    from bot.brokers import make_broker
    run_cycle(cfg, make_broker(cfg), dry_run=a.dry_run or a.cmd == "status", force=a.force)


if __name__ == "__main__":
    main()
