//+------------------------------------------------------------------+
//| TrendBreakoutEA.mq5                                              |
//| 추세추종: 돈치안 돌파 + EMA 추세필터 + ATR 트레일링 스탑         |
//| 파이썬 백테스트(futures-bot/bot/strategy.py)와 같은 로직.        |
//|                                                                  |
//| 차트 1개 = 심볼 1개. 여러 심볼은 각 차트에 EA를 붙이고 Magic을   |
//| 같게 두면 레버리지 상한·킬스위치를 계좌 단위로 함께 적용한다.    |
//+------------------------------------------------------------------+
#property copyright "futures-bot"
#property version   "1.00"
#property description "Donchian breakout + EMA filter + ATR trailing stop, with account-level risk limits"

#include <Trade\Trade.mqh>

input group "전략"
input int    InpEmaFast       = 50;    // EMA 빠른선
input int    InpEmaSlow       = 200;   // EMA 느린선 (추세 필터)
input int    InpEntryLookback = 20;    // 돌파 기준 봉 수
input int    InpAtrPeriod     = 14;    // ATR 기간
input double InpInitStopAtr   = 2.0;   // 진입 손절 = ATR x
input double InpTrailStopAtr  = 3.0;   // 트레일링 손절 = ATR x

input group "리스크 관리"
input double InpRiskPerTrade  = 0.02;  // 1회 손절 시 자산 대비 손실 (0.02 = 2%)
input double InpMaxLeverage   = 3.0;   // 전체 명목가치 / 자산 상한
input double InpKillDrawdown  = 0.40;  // 시작자산 대비 이만큼 잃으면 전부 청산 후 정지
input double InpDailyLoss     = 0.06;  // 하루 손실 한도 (넘으면 그날 신규 진입 금지)
input double InpStartEquity   = 0;     // 시작자산 (0 = 처음 붙일 때의 자산)
input bool   InpResetKill     = false; // true로 한 번 실행하면 킬스위치/시작자산 초기화

input group "기타"
input long   InpMagic         = 20261215;
input int    InpSlippagePts   = 50;

CTrade   trade;
int      hEmaF = INVALID_HANDLE, hEmaS = INVALID_HANDLE, hAtr = INVALID_HANDLE;
datetime lastBar = 0;
string   gvStart, gvKilled, gvDay, gvDayEq;

//+------------------------------------------------------------------+
int OnInit()
{
   hEmaF = iMA(_Symbol, _Period, InpEmaFast, 0, MODE_EMA, PRICE_CLOSE);
   hEmaS = iMA(_Symbol, _Period, InpEmaSlow, 0, MODE_EMA, PRICE_CLOSE);
   hAtr  = iATR(_Symbol, _Period, InpAtrPeriod);
   if(hEmaF == INVALID_HANDLE || hEmaS == INVALID_HANDLE || hAtr == INVALID_HANDLE)
   {
      Print("지표 핸들 생성 실패");
      return INIT_FAILED;
   }

   trade.SetExpertMagicNumber(InpMagic);
   trade.SetDeviationInPoints(InpSlippagePts);
   trade.SetTypeFillingBySymbol(_Symbol);

   string p = "TBEA_" + IntegerToString(InpMagic) + "_";
   gvStart  = p + "start";
   gvKilled = p + "killed";
   gvDay    = p + "day";
   gvDayEq  = p + "dayeq";

   if(InpResetKill)
   {
      GlobalVariableDel(gvStart);
      GlobalVariableDel(gvKilled);
      Print("킬스위치/시작자산을 초기화했습니다. 입력값 InpResetKill 을 다시 false 로 바꾸세요.");
   }
   if(!GlobalVariableCheck(gvStart))
      GlobalVariableSet(gvStart, InpStartEquity > 0 ? InpStartEquity : AccountInfoDouble(ACCOUNT_EQUITY));

   PrintFormat("시작자산 %.2f, 킬스위치 %.2f 이하에서 정지",
               GlobalVariableGet(gvStart), GlobalVariableGet(gvStart) * (1 - InpKillDrawdown));
   return INIT_SUCCEEDED;
}

//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   if(hEmaF != INVALID_HANDLE) IndicatorRelease(hEmaF);
   if(hEmaS != INVALID_HANDLE) IndicatorRelease(hEmaS);
   if(hAtr  != INVALID_HANDLE) IndicatorRelease(hAtr);
}

//+------------------------------------------------------------------+
void OnTick()
{
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);

   // ---- 킬스위치 (매 틱 확인) ----
   if(GlobalVariableCheck(gvKilled) && GlobalVariableGet(gvKilled) > 0)
   {
      CloseAll();
      return;
   }
   double start = GlobalVariableGet(gvStart);
   if(start > 0 && eq <= start * (1 - InpKillDrawdown))
   {
      GlobalVariableSet(gvKilled, 1);
      CloseAll();
      Alert(StringFormat("킬스위치 발동: 자산 %.2f (시작 %.2f). 모든 포지션 청산, 매매 정지.", eq, start));
      return;
   }

   // ---- 일일 손실 기준점 ----
   double today = (double)(TimeCurrent() / 86400);
   if(!GlobalVariableCheck(gvDay) || GlobalVariableGet(gvDay) != today)
   {
      GlobalVariableSet(gvDay, today);
      GlobalVariableSet(gvDayEq, eq);
   }

   // ---- 새 봉이 열렸을 때만 판단 (직전 확정봉 기준) ----
   datetime t = iTime(_Symbol, _Period, 0);
   if(t == 0 || t == lastBar) return;
   if(OnNewBar()) lastBar = t;
}

//+------------------------------------------------------------------+
//| 반환값 false = 데이터 미준비, 다음 틱에 재시도                   |
//+------------------------------------------------------------------+
bool OnNewBar()
{
   if(Bars(_Symbol, _Period) < InpEmaSlow + InpEntryLookback + 5) return true;

   double emaF[], emaS[], atr[];
   if(CopyBuffer(hEmaF, 0, 1, 1, emaF) != 1) return false;
   if(CopyBuffer(hEmaS, 0, 1, 1, emaS) != 1) return false;
   if(CopyBuffer(hAtr,  0, 1, 1, atr)  != 1) return false;

   double close1 = iClose(_Symbol, _Period, 1);
   int hiIdx = iHighest(_Symbol, _Period, MODE_HIGH, InpEntryLookback, 2);
   int loIdx = iLowest(_Symbol,  _Period, MODE_LOW,  InpEntryLookback, 2);
   if(close1 <= 0 || hiIdx < 0 || loIdx < 0 || atr[0] <= 0) return false;
   double dcHi = iHigh(_Symbol, _Period, hiIdx);
   double dcLo = iLow(_Symbol,  _Period, loIdx);

   int sig = 0;
   if(close1 > dcHi && emaF[0] > emaS[0]) sig = 1;
   else if(close1 < dcLo && emaF[0] < emaS[0]) sig = -1;

   // ---- 보유 포지션 관리 ----
   ulong ticket; int side;
   if(GetPosition(ticket, side))
   {
      if(sig == -side)
      {
         if(!trade.PositionClose(ticket))
         {
            PrintFormat("반대 신호 청산 실패: %d", trade.ResultRetcode());
            return true;
         }
         // 청산 후 아래에서 반대 방향 진입
      }
      else
      {
         TrailStop(ticket, side, atr[0]);
         return true;
      }
   }

   if(sig == 0) return true;

   // ---- 신규 진입 ----
   double eq = AccountInfoDouble(ACCOUNT_EQUITY);
   if(eq < GlobalVariableGet(gvDayEq) * (1 - InpDailyLoss))
   {
      Print("일일 손실 한도 도달 - 오늘은 신규 진입 안 함");
      return true;
   }

   double price = (sig == 1) ? SymbolInfoDouble(_Symbol, SYMBOL_ASK) : SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double sl    = NormPrice(price - sig * InpInitStopAtr * atr[0]);
   if(!StopDistanceOk(price, sl)) return true;

   double lots = CalcLots(price, sl, sig);
   if(lots <= 0) return true;

   bool ok = (sig == 1) ? trade.Buy(lots, _Symbol, 0, sl, 0, "TBEA long")
                        : trade.Sell(lots, _Symbol, 0, sl, 0, "TBEA short");
   if(!ok) PrintFormat("주문 실패: %d %s", trade.ResultRetcode(), trade.ResultRetcodeDescription());
   return true;
}

//+------------------------------------------------------------------+
//| 진입 이후 최고(최저) 종가 기준으로 손절을 유리한 쪽으로만 이동    |
//| 상태를 저장하지 않으므로 재시작해도 그대로 이어진다               |
//+------------------------------------------------------------------+
void TrailStop(ulong ticket, int side, double atr)
{
   if(!PositionSelectByTicket(ticket)) return;
   double entry = PositionGetDouble(POSITION_PRICE_OPEN);
   double curSL = PositionGetDouble(POSITION_SL);
   double curTP = PositionGetDouble(POSITION_TP);
   int shift = iBarShift(_Symbol, _Period, (datetime)PositionGetInteger(POSITION_TIME));
   if(shift < 1) return;   // 진입한 봉이 아직 확정 전

   double best = entry;
   for(int i = 1; i <= shift; i++)
   {
      double c = iClose(_Symbol, _Period, i);
      best = (side == 1) ? MathMax(best, c) : MathMin(best, c);
   }

   double newSL = NormPrice(best - side * InpTrailStopAtr * atr);
   double tick  = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   bool better  = (curSL == 0) || (side == 1 ? newSL > curSL + tick / 2 : newSL < curSL - tick / 2);
   if(!better) return;

   double mkt = (side == 1) ? SymbolInfoDouble(_Symbol, SYMBOL_BID) : SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   if(!StopDistanceOk(mkt, newSL)) return;
   // 이미 가격이 새 손절선을 넘었으면 즉시 청산 (백테스트와 동일하게 처리)
   if((side == 1 && mkt <= newSL) || (side == -1 && mkt >= newSL))
   {
      trade.PositionClose(ticket);
      return;
   }
   if(!trade.PositionModify(ticket, newSL, curTP))
      PrintFormat("손절 이동 실패: %d", trade.ResultRetcode());
}

//+------------------------------------------------------------------+
//| 손절 시 손실 = 자산 x 리스크 가 되도록 랏 계산, 레버리지 상한 적용 |
//+------------------------------------------------------------------+
double CalcLots(double price, double sl, int sig)
{
   double vpu = ValuePerUnit(_Symbol);   // 1랏, 가격 1.0 변동 시 계좌통화 손익
   if(vpu <= 0) return 0;

   double eq        = AccountInfoDouble(ACCOUNT_EQUITY);
   double lossPerLot = MathAbs(price - sl) * vpu;
   if(lossPerLot <= 0) return 0;
   double lots = eq * InpRiskPerTrade / lossPerLot;

   double room = eq * InpMaxLeverage - OpenNotional();
   lots = MathMin(lots, MathMax(room, 0) / (price * vpu));

   double step = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   double vmin = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double vmax = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   lots = MathFloor(lots / step) * step;
   if(lots < vmin)
   {
      // 최소 랏으로 올려서 들어가면 정해진 리스크를 넘으므로 진입하지 않는다
      PrintFormat("계산 랏 %.4f < 최소 랏 %.4f: 자산 대비 리스크가 커서 진입 생략", lots, vmin);
      return 0;
   }
   lots = MathMin(lots, vmax);

   double margin;
   ENUM_ORDER_TYPE type = (sig == 1) ? ORDER_TYPE_BUY : ORDER_TYPE_SELL;
   if(!OrderCalcMargin(type, _Symbol, lots, price, margin)) return 0;
   if(margin > AccountInfoDouble(ACCOUNT_MARGIN_FREE) * 0.9)
   {
      Print("증거금 부족 - 진입 생략");
      return 0;
   }
   int digits = (int)MathMax(0, MathCeil(-MathLog10(step)));
   return NormalizeDouble(lots, digits);
}

double ValuePerUnit(string sym)
{
   double ts = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_SIZE);
   double tv = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE_LOSS);
   if(tv <= 0) tv = SymbolInfoDouble(sym, SYMBOL_TRADE_TICK_VALUE);
   if(ts <= 0 || tv <= 0) return 0;
   return tv / ts;
}

// 이 EA(같은 Magic)가 가진 모든 심볼 포지션의 명목가치 합 (계좌통화)
double OpenNotional()
{
   double total = 0;
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong tk = PositionGetTicket(i);
      if(tk == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic) continue;
      string sym = PositionGetString(POSITION_SYMBOL);
      total += PositionGetDouble(POSITION_VOLUME) * PositionGetDouble(POSITION_PRICE_CURRENT) * ValuePerUnit(sym);
   }
   return total;
}

bool GetPosition(ulong &ticket, int &side)
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong tk = PositionGetTicket(i);
      if(tk == 0) continue;
      if(PositionGetString(POSITION_SYMBOL) != _Symbol) continue;
      if(PositionGetInteger(POSITION_MAGIC) != InpMagic) continue;
      ticket = tk;
      side = (PositionGetInteger(POSITION_TYPE) == POSITION_TYPE_BUY) ? 1 : -1;
      return true;
   }
   return false;
}

void CloseAll()
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
   {
      ulong tk = PositionGetTicket(i);
      if(tk == 0 || PositionGetInteger(POSITION_MAGIC) != InpMagic) continue;
      if(!trade.PositionClose(tk))
         PrintFormat("청산 실패 #%I64u: %d", tk, trade.ResultRetcode());
   }
}

bool StopDistanceOk(double price, double sl)
{
   double minDist = SymbolInfoInteger(_Symbol, SYMBOL_TRADE_STOPS_LEVEL) * SymbolInfoDouble(_Symbol, SYMBOL_POINT);
   return MathAbs(price - sl) > minDist;
}

double NormPrice(double p)
{
   double ts = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   if(ts <= 0) return NormalizeDouble(p, _Digits);
   return NormalizeDouble(MathRound(p / ts) * ts, _Digits);
}
//+------------------------------------------------------------------+
