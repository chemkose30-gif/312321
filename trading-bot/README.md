# 해외주식 자동매매 에이전트 ($500 소액 계좌용)

미국 ETF를 하루 한 번 자동으로 사고파는 봇입니다.
**나스닥100이 200일 이동평균 위에 있을 때만 (레버리지) 나스닥 ETF를 들고, 아래로 꺾이면 단기 국채(SGOV)로 피신**합니다.
그리고 계좌가 손실한도(기본 $250) 밑으로 떨어지면 스스로 멈춰서 **전액을 잃는 일을 막습니다.**

> ⚠️ 수익 보장은 없습니다. 아래 숫자는 모두 과거 데이터 백테스트이며, 미래에 같은 결과가 나온다는 뜻이 아닙니다.
> 반드시 `LIVE=false`(모의투자)로 몇 주 이상 돌려보고 결정하세요.

## 전략과 근거

| 규칙 | 내용 |
|---|---|
| 신호 | QQQ(나스닥100) 전일 종가 vs 200일 이동평균, ±3% 밴드(휩소 방지) |
| 상승추세 | 프리셋 위험자산 보유: `safe`=QQQM(1배) / `growth`=QLD(2배, 기본) / `aggressive`=TQQQ(3배) |
| 하락추세 | SGOV(0~3개월 미국 국채 ETF) — 사실상 이자 받는 현금 |
| 손실한도 | 평가금액 < `KILL_SWITCH_USD` 이면 위험자산 전량 매도 후 SGOV 유지(정지) |
| 소액 대응 | 정수 주만 살 수 있는 한국투자증권 API에 맞춰 단가 낮은 ETF 사용, 남는 돈은 SGOV |

참고한 자료: Meb Faber *A Quantitative Approach to Tactical Asset Allocation* (200일선 추세필터),
Gayed & Bilello *Leverage for the Long Run* (200일선 위에서만 레버리지),
Antonacci *Dual Momentum* / Keller *13612W 모멘텀*(테스트해봤지만 이 기간엔 성과가 떨어져 채택 안 함),
한국투자증권 공식 GitHub `koreainvestment/open-trading-api`(API 사양), GitHub의 Alpaca 봇 예제들.

### 백테스트 (시작 $500, 손실한도 $250, 수수료 편도 0.25%)

`python backtest.py` 로 직접 재현할 수 있습니다. 2008년 이전 레버리지 ETF는 QQQ로 합성했습니다.

| 2008-01 ~ 2026-12 | 최종 | 연복리 | 최대낙폭 |
|---|---:|---:|---:|
| 에이전트 safe (1x + 추세) | $3,382 | +10.6% | -28% |
| **에이전트 growth (2x + 추세)** | **$11,733** | **+18.1%** | **-50%** |
| 에이전트 aggressive (3x + 추세) | $312 | -2.5% | -52% ← 2008년에 손실한도 걸려 정지 |
| 나스닥 그냥 보유 (1x) | $6,919 | +15.0% | -49% |
| 3배 레버리지 그냥 보유 | $38,788 | +26.1% | **-93%** |

| 2001-01 ~ 2026-12 (닷컴 붕괴 포함) | 최종 | 연복리 | 최대낙폭 |
|---|---:|---:|---:|
| 에이전트 growth (2x + 추세) | $17,420 | +14.7% | -50% |
| 에이전트 aggressive (3x + 추세) | $39,355 | +18.3% | -66% |
| 3배 레버리지 그냥 보유 | $2,636 | +7.8% | **-100%** |

읽는 법:
- 3배를 그냥 들고 있으면 2001년 시작 시 **사실상 전액 손실**. "다 잃으면 끝"이라는 조건에서는 탈락.
- 추세필터는 상승장 수익을 일부 포기하는 대신 폭락장의 대부분을 피합니다.
- 그래서 기본값은 `growth`(2배 + 추세필터). 그래도 **-50% 낙폭은 충분히 가능**하니 감당 가능한 금액만 넣으세요.
- 레버리지 ETF는 횡보장에서 손실이 커집니다(변동성 손실). 2015~2016, 2022 같은 해에는 손해를 봅니다.

## 빠른 시작

```bash
cd trading-bot
pip install -r requirements.txt
cp .env.example .env          # 기본값: BROKER=sim (돈 안 쓰는 가상계좌)
python run.py status          # 현재 신호와 계획만 확인
python run.py                 # 1회 실행 (가상 주문)
python backtest.py            # 백테스트
python -m pytest -q tests     # 테스트
```

실행 기록은 `state/trades.csv`, `state/equity.csv` 에 쌓입니다.

## 실제 증권사 연결

### 한국투자증권 (국내 투자자 추천)
1. 한국투자증권 계좌 개설 + **해외주식 거래 신청**, 원화를 달러로 환전(또는 통합증거금 신청).
2. [KIS Developers](https://apiportal.koreainvestment.com)에서 Open API 신청 → 앱키/시크릿 발급.
   먼저 **모의투자 계좌**를 따로 신청해서 모의용 앱키로 테스트하세요.
3. `.env` 에 `BROKER=kis`, `KIS_APPKEY`, `KIS_APPSECRET`, `KIS_ACCOUNT` 입력, `LIVE=false` 로 모의 테스트.
4. 몇 주 동안 문제가 없으면 실전 앱키로 바꾸고 `LIVE=true`.

미국 주식은 지정가 주문만 지원돼서, 봇은 현재가 ±0.5% 지정가로 즉시 체결되게 주문합니다.

### Alpaca (미국 증권사, 소수점 주식 지원)
페이퍼 계좌는 이메일만으로 만들 수 있습니다. `.env` 에 `BROKER=alpaca`, `ALPACA_KEY/SECRET` 입력.
실계좌 개설 가능 여부는 거주 국가에 따라 다르니 Alpaca에서 확인하세요.

## 자동 실행 (하루 1회, 미국장 중)

미국 정규장(한국시간 23:30~06:00, 서머타임 22:30~05:00) 중에 하루 한 번만 돌리면 됩니다.
장 시간이 아니면 봇은 주문하지 않고 넘어갑니다.

- 내 PC/서버 (cron, 한국시간 매일 00:40 화~토):
  ```bash
  40 0 * * 2-6 cd /경로/trading-bot && /usr/bin/python3 run.py >> state/cron.log 2>&1
  ```
- GitHub Actions: `deploy/github-actions.yml` 을 `.github/workflows/` 로 복사하고 Secrets 등록.
- 텔레그램 알림: `.env` 에 `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` 를 넣으면 매일 결과를 보내줍니다.

## 구조

```
run.py               실행기 (run / status / backtest)
backtest.py          라이브와 같은 규칙의 백테스트
bot/strategy.py      200일선 + 밴드 추세 신호, 프리셋
bot/agent.py         잔고 확인 → 손실한도 점검 → 목표 포트폴리오 → 매도 후 매수
bot/brokers/kis.py   한국투자증권 해외주식 API
bot/brokers/alpaca.py
bot/brokers/sim.py   로컬 가상계좌
```

봇은 자기가 관리하는 종목(QQQM/QLD/TQQQ/SGOV)만 건드리고, 같은 계좌의 다른 보유 종목은 손대지 않습니다.
