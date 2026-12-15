"""매매 에이전트: 하루 한 번 실행 -> 신호 확인 -> 리스크 점검 -> 목표 포트폴리오로 리밸런싱."""
from __future__ import annotations

import csv
import math
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .brokers.base import Broker, OrderResult
from .data import completed_closes, us_market_open
from .notify import notify
from .strategy import PRESETS, SAFE_ASSET, SIGNAL_TICKER, compute_signal, target_asset

MANAGED = set(PRESETS.values()) | {SAFE_ASSET}  # 봇이 관리하는 종목 (다른 보유 종목은 건드리지 않음)
FRICTION = 0.004  # 수수료 + 지정가 여유폭 대비 버퍼


@dataclass
class Plan:
    equity: float
    target: str
    halted: bool
    desired: dict[str, float]
    current: dict[str, float]
    sells: list[tuple[str, float]] = field(default_factory=list)
    buys: list[str] = field(default_factory=list)


def _qty(budget: float, px: float, fractional: bool) -> float:
    q = budget / (px * (1 + FRICTION))
    return math.floor(q * 1000) / 1000 if fractional else float(math.floor(q))


def make_plan(cfg, broker: Broker, signal) -> Plan:
    pos = {s: q for s, q in broker.positions().items() if s in MANAGED}
    cash = broker.cash()
    px = {s: broker.price(s) for s in set(pos) | MANAGED}
    equity = cash + sum(q * px[s] for s, q in pos.items())

    halted = equity < cfg.kill_switch_usd
    target = SAFE_ASSET if halted else target_asset(signal, cfg.preset)

    investable = equity * (1 - cfg.cash_reserve)
    desired = {target: _qty(investable, px[target], broker.fractional)}
    if target != SAFE_ASSET:  # 정수 주라서 남는 돈은 단기채(SGOV)에 넣어 이자라도 받음
        left = investable - desired[target] * px[target] * (1 + FRICTION)
        sq = _qty(left, px[SAFE_ASSET], broker.fractional)
        if sq > 0:
            desired[SAFE_ASSET] = sq

    plan = Plan(equity, target, halted, desired, pos)
    tol = cfg.rebalance_tolerance * equity
    for s in sorted(set(pos) | set(desired)):
        cur, want = pos.get(s, 0.0), desired.get(s, 0.0)
        diff_val = (want - cur) * px[s]
        switching = (cur > 0) != (want > 0)  # 종목 교체(완전 매도/신규 매수)는 항상 실행
        if not switching and abs(diff_val) < tol:
            continue
        if want < cur:
            plan.sells.append((s, cur - want))
        elif want > cur:
            plan.buys.append(s)
    plan._px = px  # type: ignore[attr-defined]
    return plan


def _log(cfg, name: str, row: dict) -> None:
    p = Path(cfg.state_dir) / name
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists()
    with p.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def run_cycle(cfg, broker: Broker, dry_run: bool = False, force: bool = False) -> Plan:
    now = datetime.now().isoformat(timespec="seconds")
    signal = compute_signal(completed_closes(SIGNAL_TICKER), cfg.sma_days, cfg.band)
    plan = make_plan(cfg, broker, signal)
    px = plan._px  # type: ignore[attr-defined]

    mode = f"{broker.name}/{'실전' if cfg.live else '모의'}/{cfg.preset}"
    pnl = plan.equity / cfg.initial_capital - 1
    lines = [f"[{mode}] {signal.describe()}",
             f"평가금액 ${plan.equity:,.2f} (원금 대비 {pnl:+.1%}) | 목표: {plan.target}"
             + (" | ⚠ 손실한도 도달: 위험자산 청산 후 정지" if plan.halted else "")]

    if not plan.sells and not plan.buys:
        lines.append("변경 없음 (보유 유지)")
    elif dry_run:
        lines += [f"(dry-run) 매도 {s} {q:g}주" for s, q in plan.sells]
        lines += [f"(dry-run) 매수 {s} {plan.desired[s] - plan.current.get(s, 0):g}주" for s in plan.buys]
    elif broker.name != "sim" and not us_market_open() and not force:
        lines.append("미국 정규장이 아니어서 주문 보류 (다음 실행 때 다시 시도)")
    else:
        results: list[OrderResult] = []
        for s, q in plan.sells:
            results.append(broker.order(s, "sell", q, px[s]))
        if plan.sells:
            broker.wait_settled()
        cash = broker.cash()
        budget_left = cash * (1 - cfg.cash_reserve / 2)
        for s in sorted(plan.buys, key=lambda x: x != plan.target):  # 목표 종목 먼저
            need = plan.desired[s] - broker.positions().get(s, 0.0)
            q = min(need, _qty(budget_left, px[s], broker.fractional))
            if q <= 0:
                continue
            r = broker.order(s, "buy", q, px[s])
            results.append(r)
            if r.ok:
                budget_left -= q * px[s] * (1 + FRICTION)
        for r in results:
            lines.append(f"{'✅' if r.ok else '❌'} {r.side} {r.symbol} {r.qty:g}주 @ {r.price:.2f} {r.message}")
            _log(cfg, "trades.csv", {"time": now, "broker": mode, "side": r.side, "symbol": r.symbol,
                                     "qty": r.qty, "price": round(r.price, 4), "ok": r.ok, "msg": r.message})

    _log(cfg, "equity.csv", {"time": now, "broker": mode, "equity": round(plan.equity, 2),
                             "target": plan.target, "trend_up": signal.trend_up, "halted": plan.halted})
    notify(cfg, "\n".join(lines))
    return plan
