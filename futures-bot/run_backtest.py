"""사용법: python run_backtest.py [시작 YYYY-MM] [끝 YYYY-MM]"""
import sys
from bot.config import Config
from bot import data, backtest

start = sys.argv[1] if len(sys.argv) > 1 else "2020-01"
end = sys.argv[2] if len(sys.argv) > 2 else "2026-11"
cfg = Config()
dfs = {s: data.load(s, cfg.timeframe, "2020-01", "2026-11") for s in cfg.symbols}
dfs = {s: d.loc[start:end] for s, d in dfs.items()}
r = backtest.run(dfs, cfg)
print(f"기간 {start}~{end} | 시작 ${cfg.starting_equity:.0f} → 최종 ${r['final']:.0f} "
      f"({r['ret']*100:+.1f}%) | 최대낙폭 {r['max_dd']*100:.1f}% | 거래 {r['trades']}회 "
      f"| 승률 {r['win_rate']*100:.0f}% | 킬스위치 {'발동' if r['killed'] else '미발동'}")
yearly = r["curve"].resample("YE").last()
prev = cfg.starting_equity
for t, v in yearly.items():
    print(f"  {t.year}: ${v:,.0f} ({(v/prev-1)*100:+.1f}%)"); prev = v
