"""여러 심볼이 자산을 공유하는 봉 단위 백테스트 (수수료·슬리피지·펀딩비 포함)."""
import pandas as pd

from .config import Config
from . import strategy as S

BAR_HOURS = {"1h": 1, "4h": 4, "1d": 24}


def run(data: dict, cfg: Config) -> dict:
    dfs = {s: S.add_indicators(d, cfg) for s, d in data.items()}
    times = sorted(set().union(*[d.index for d in dfs.values()]))
    fund = cfg.funding_per_8h * BAR_HOURS[cfg.timeframe] / 8
    cost = cfg.taker_fee + cfg.slippage

    eq, peak, max_dd = cfg.starting_equity, cfg.starting_equity, 0.0
    pos, pending, trades, curve = {}, {}, [], []
    day, day_start, killed = None, eq, False

    def close(sym, price, t, why):
        nonlocal eq
        p = pos.pop(sym)
        pnl = p["side"] * (price - p["entry"]) * p["qty"] - price * p["qty"] * cost
        eq += pnl
        trades.append(dict(sym=sym, side=p["side"], entry_t=p["t"], exit_t=t,
                           entry=p["entry"], exit=price, pnl=pnl + p["entry_cost"], why=why))

    for t in times:
        if t.date() != day:
            day, day_start = t.date(), eq
        for sym, df in dfs.items():
            if t not in df.index:
                continue
            row = df.loc[t]
            # 1) 대기 중인 진입을 이번 봉 시가에 체결
            if sym in pending and not killed and eq > day_start * (1 - cfg.daily_loss_limit):
                side, atr = pending.pop(sym)
                entry = row["open"] * (1 + side * cfg.slippage)
                stop = S.initial_stop(side, entry, atr, cfg)
                notional = sum(p["qty"] * p["entry"] for p in pos.values())
                qty = S.position_size(eq, entry, stop, notional, cfg, sym)
                if qty > 0:
                    c = entry * qty * cfg.taker_fee
                    eq -= c
                    pos[sym] = dict(side=side, qty=qty, entry=entry, stop=stop, best=entry, t=t, entry_cost=-c)
            pending.pop(sym, None)
            # 2) 봉 안에서 스탑 체크 (갭이면 시가 체결)
            if sym in pos:
                p = pos[sym]
                eq -= p["qty"] * row["open"] * fund
                hit = row["low"] <= p["stop"] if p["side"] == 1 else row["high"] >= p["stop"]
                if hit:
                    px = min(p["stop"], row["open"]) if p["side"] == 1 else max(p["stop"], row["open"])
                    close(sym, px, t, "stop")
            # 3) 종가 확정 후: 스탑 이동, 반대 신호면 청산, 신규 신호 예약
            sig = S.entry_signal(row)
            if sym in pos:
                p = pos[sym]
                if sig == -p["side"]:
                    close(sym, row["close"], t, "reverse")
                else:
                    p["stop"] = S.trail_stop(p, row, cfg)
            if sig != 0 and sym not in pos and not killed:
                pending[sym] = (sig, row["atr"])
        # 미실현 포함 평가
        mtm = eq + sum(p["side"] * (dfs[s].loc[t, "close"] - p["entry"]) * p["qty"]
                       for s, p in pos.items() if t in dfs[s].index)
        peak = max(peak, mtm)
        max_dd = max(max_dd, 1 - mtm / peak)
        curve.append((t, mtm))
        if not killed and mtm <= cfg.starting_equity * (1 - cfg.kill_switch_drawdown):
            killed = True
            for s in list(pos):
                close(s, dfs[s].loc[t, "close"] if t in dfs[s].index else pos[s]["entry"], t, "kill")
        if mtm <= 0:
            break

    tr = pd.DataFrame(trades)
    curve = pd.Series(dict(curve))
    wins = (tr["pnl"] > 0).mean() if len(tr) else 0
    return dict(final=curve.iloc[-1], ret=curve.iloc[-1] / cfg.starting_equity - 1, max_dd=max_dd,
                trades=len(tr), win_rate=wins, killed=killed, curve=curve, trade_log=tr)
