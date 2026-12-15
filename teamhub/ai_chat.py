"""💬 TeamHub AI 채팅 — 직원이 TeamHub 자료(재고·거래명세서·입고·원가·일계장 등)를 말로 물어보면 AI 가 찾아 답함.

- AI 는 TeamHub 데이터베이스를 **읽기만** 함 (읽기 전용으로 열고, SELECT 만, 사람마다 볼 수 있는 표·칸만).
- 대화는 ai_chats 표에 저장 (API 에 보낸 그대로 — 생각 블록까지 그대로 다시 보내야 함).
- 답이 오래 걸릴 수 있어(수십 초) 뒤에서 돌리고 화면은 몇 초마다 상태를 물어봄.
"""
import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime

import ai_mail

MAX_ROUNDS = 15          # 한 질문에 도구를 부르는 최대 횟수
EFFORT = os.getenv("TEAMHUB_AI_CHAT_EFFORT", "low")   # 채팅은 빠르게 (low/medium/high) — 답이 부족하면 medium 으로
MAX_ROWS = 200
CELL_MAX = 400
RESULT_MAX = 30000       # 도구 결과 글자 수 (너무 길면 자름 — AI 에게 잘렸다고 알림)

# 아무도 못 보는 표 (비밀번호·로그인·설정(키)·알림·발송 기록)
DENY_ALL = {"sessions", "settings", "push_subs", "notifications", "mail_log", "ai_chats"}
# 원가·이익을 볼 수 있는 사람만
COST_TABLES = {"cost_sheets", "ledger", "settlements", "bank_tx"}
COST_COLUMNS = {("inv_lots", "cost_fx"), ("inv_lots", "rate"), ("inv_lots", "cost_krw"), ("inv_lots", "cost_est"),
                ("inv_lots", "stock_amt"), ("ecount_products", "buy_price")}
# 관리자만 (메일 본문)
ADMIN_TABLES = {"mail_items", "mail_archive", "bl_watch"}
# users 표는 이름·부서만
USER_COLUMNS = {"id", "name", "dept", "position", "role", "active", "username"}

TABLE_NOTES = {
    "quotes": "견적서·거래명세서 머리. doc_type='statement' 이 거래명세서(실제 판매), 'quote' 가 견적서. status='draft' 는 임시저장(판매 아님). "
              "quote_date=날짜, customer_name=거래처, supply_total=공급가액, vat_total=부가세, grand_total=합계",
    "quote_items": "견적서·거래명세서 품목 줄 (quote_id → quotes.id). name=품목, qty=수량(kg), unit_price=단가, supply=공급가액, "
                   "lot=이카운트 통관일자 칸(예: 'ZJC 260807'), wh=창고",
    "shipments": "입고예정(수입 화물). item=품목, supplier=공급사, eta=도착 예정일, status=진행 상태, bl_no/hbl_no=B/L, "
                 "cs_cleared_at=통관(수리)일, cs_status=UNI-PASS 통관 상태, arrived_at=입고일",
    "inv_lots": "재고 로트(나스 재고 엑셀). item=품목, lot_no=재고번호, bat_no=공급사 Batch, customs_date=통관일, import_qty=수입수량, "
                "stock_qty=현재 재고량(kg), packing=포장, location=위치, expiry=소비기한, cost_krw=원가(원/kg)",
    "inv_ships": "로트별 출고 기록 (lot_id → inv_lots.id). ship_date=출고일, customer=거래처, qty=출고량",
    "cost_sheets": "원가계산서 품목 줄. filename 이 '원가계산_' 으로 시작하면 TeamHub 에서 만든 것, '원가계산서(' 면 회사(원가계산 폴더)에서 올린 것. "
                   "supplier=공급사, customs_date=통관일, item=품목, qty=수량, unit_fx=외화 단가, unit_krw=원화 단가, "
                   "landed=수입단가(원/kg, 단가+통관비) — 원가",
    "ledger": "일계장(매입매출장) 판매 줄. date=판매일, item=품목, customer=매출처, supplier=매입처(뒤에 통관일 예: 'LYS 260915'), "
              "sale_price=매출단가, buy_price=매입단가, sales=매출액, purchase=매입액, profit=손익, company=이알씨/켐코스",
    "settlements": "관세사 정산서·청구서 PDF. doc_kind='bill' 은 청구서(예상경비), 'settle' 은 정산서. status: new/read/auto(자동 작성)/done/skip/bill",
    "imp_docs": "통관서류 파일(수입신고필증·인보이스·송금증 등). filename 에 '공급사/YYMMDD (품목…) 송금일 은행 환율/파일' 경로가 들어 있음",
    "lot_docs": "로트별 서류(COA·유효기간 연장 등)",
    "tasks": "업무. assignee_id/assigner_id → users.id, status, due_date=기한",
    "task_comments": "업무 댓글",
    "events": "일정(캘린더)",
    "ecount_products": "이카운트 품목 (code=품목코드)",
    "ecount_customers": "이카운트 거래처",
    "kakao_msgs": "카카오톡 발주 메시지. is_order=1 이 발주, order_json=읽은 발주 내용",
    "delivery_jobs": "납품서류 폴더 만들기 작업",
    "doc_index": "통관서류 PDF 에서 읽은 필증·확인증 목록",
    "users": "직원 (id, name, dept, position 만 보임)",
    "mail_items": "받은 메일(업무 분류용)",
    "mail_archive": "메일 보관함",
    "bank_tx": "은행 입출금",
    "ecount_log": "이카운트 전송 기록",
    "ecount_warehouses": "이카운트 창고",
    "bl_watch": "B/L 조회 대기",
}

SYSTEM = """당신은 TeamHub 의 업무 도우미입니다. TeamHub 는 향료·화학 원료를 수입해 파는 회사(주식회사 이알씨, 주식회사 켐코스)의 사내 업무 시스템입니다.
직원이 재고, 판매(거래명세서), 입고·통관, 원가계산서, 일계장(매입매출), 업무·일정 등을 물어보면 TeamHub 데이터베이스(SQLite)를 조회해서 답합니다.

일하는 방법:
- 숫자나 사실은 반드시 run_sql 로 조회한 결과로 답하세요. 조회하지 않은 숫자를 지어내지 마세요. 찾을 수 없으면 없다고 말하세요.
- 품목·거래처 이름은 표기가 제각각입니다(대소문자, 띄어쓰기, '(25kg *4)' 같은 포장 표시, 제품코드). 처음엔 LIKE '%핵심단어%' 로 넓게 찾고 좁히세요.
- 빨리 답하는 게 중요합니다. 필요한 조회는 한 번에 여러 개(동시에) 부르고, 한두 번 조회로 답할 수 있으면 바로 답하세요.
- 날짜는 'YYYY-MM-DD' 글자입니다. 일계장 매입처나 이카운트 통관일자 칸의 'ZJC 260807' 같은 6자리는 통관일(YYMMDD)입니다.
- 조회는 읽기만 됩니다. 자료를 고쳐 달라고 하면 TeamHub 어느 화면에서 하면 되는지 알려 주세요.
- 볼 권한이 없는 표나 칸은 조회가 안 되거나 빈칸으로 나옵니다. 그런 자료는 관리자에게 물어보라고 하세요.

답하는 방법:
- 한국어로, 짧고 분명하게. 결론을 먼저 쓰고 근거(어느 자료, 몇 건)를 붙이세요.
- 여러 줄을 보여줄 때는 마크다운 표를 쓰세요. 금액은 원 단위 쉼표(예: 1,234,000원), 수량은 kg.
- 확실하지 않거나 자료가 서로 다르면 그렇다고 말하세요."""


def _allowed(user: dict, can_cost: bool):
    """(표 이름 → 볼 수 있는지 함수, users·원가 칸 처리) — sqlite authorizer 에서 씀."""
    admin = user.get("role") == "admin"

    def table_ok(t):
        if t in DENY_ALL:
            return False
        if t in COST_TABLES and not can_cost:
            return False
        if t in ADMIN_TABLES and not admin:
            return False
        return True
    return table_ok


def schema_text(db_path: str, user: dict, can_cost: bool) -> str:
    table_ok = _allowed(user, can_cost)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                                           " AND name NOT LIKE '%fts%' ORDER BY name")]
        lines = []
        for n in names:
            if not table_ok(n):
                continue
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({n})")]
            if n == "users":
                cols = [c for c in cols if c in USER_COLUMNS]
            if not can_cost:
                cols = [c for c in cols if (n, c) not in COST_COLUMNS]
            note = TABLE_NOTES.get(n, "")
            lines.append(f"- {n}({', '.join(cols)})" + (f" — {note}" if note else ""))
    finally:
        con.close()
    return "데이터베이스 표 (볼 수 있는 것만):\n" + "\n".join(lines)


def run_sql(db_path: str, sql: str, user: dict, can_cost: bool) -> dict:
    """읽기 전용으로 SELECT 한 개만. 권한 없는 표는 막고, 권한 없는 칸은 빈칸(NULL)으로."""
    q = (sql or "").strip().rstrip(";").strip()
    if not re.match(r"(?is)^(select|with)\b", q) or ";" in q:
        return {"error": "SELECT (또는 WITH … SELECT) 문 하나만 쓸 수 있습니다."}
    table_ok = _allowed(user, can_cost)
    denied = []

    def auth(action, a1, a2, dbname, trigger):
        if action == sqlite3.SQLITE_SELECT:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            t, col = a1 or "", a2 or ""
            if t.startswith("sqlite_"):
                return sqlite3.SQLITE_DENY
            if not table_ok(t):
                denied.append(t)
                return sqlite3.SQLITE_DENY
            if t == "users" and col not in USER_COLUMNS:
                return sqlite3.SQLITE_IGNORE
            if not can_cost and (t, col) in COST_COLUMNS:
                return sqlite3.SQLITE_IGNORE
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_DENY if (a2 or "").lower() in ("load_extension", "readfile", "writefile") else sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_RECURSIVE:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
    t0 = time.time()
    con.set_progress_handler(lambda: 1 if time.time() - t0 > 8 else 0, 20000)   # 8초 넘으면 멈춤
    try:
        con.set_authorizer(auth)
        cur = con.execute(q)
        cols = [d[0] for d in cur.description or []]
        rows = cur.fetchmany(MAX_ROWS + 1)
    except sqlite3.DatabaseError as e:
        msg = str(e)
        if denied:
            msg = f"볼 권한이 없는 표입니다: {', '.join(sorted(set(denied)))}"
        elif "interrupted" in msg:
            msg = "조회가 8초 넘게 걸려 멈췄습니다. 조건을 좁혀 주세요."
        return {"error": msg}
    finally:
        con.close()
    more = len(rows) > MAX_ROWS
    out = [[(v[:CELL_MAX] + "…") if isinstance(v, str) and len(v) > CELL_MAX else v for v in r] for r in rows[:MAX_ROWS]]
    return {"columns": cols, "rows": out, "row_count": len(out), "truncated": more}


TOOLS = [
    {
        "name": "run_sql",
        "description": "TeamHub 데이터베이스(SQLite)에 SELECT 문 하나를 실행해 결과를 받습니다 (최대 200줄, 읽기 전용). "
                       "WITH 절·JOIN·GROUP BY·집계 함수 모두 됩니다. 결과가 200줄을 넘으면 truncated=true — 조건이나 집계로 줄이세요.",
        "input_schema": {
            "type": "object",
            "properties": {"sql": {"type": "string", "description": "SQLite SELECT 문"},
                           "purpose": {"type": "string", "description": "이 조회로 무엇을 알아보려는지 한 줄 (화면에 보여줌)"}},
            "required": ["sql", "purpose"],
            "additionalProperties": False,
        },
        "strict": True,
    },
]


def _client():
    import anthropic
    if ai_mail._client is None:
        ai_mail._client = anthropic.Anthropic(api_key=ai_mail.API_KEY, timeout=300.0)
    return ai_mail._client


def _dump(blocks) -> list:
    """API 응답 블록 → 저장·다시 보내기용 dict (생각 블록 등도 그대로)."""
    return [b.model_dump(exclude_none=True) if hasattr(b, "model_dump") else b for b in blocks]


def make_prefix(db_path: str, user: dict, can_cost: bool, extra_tools: dict = None) -> dict:
    """대화를 시작할 때 한 번 만들어 저장하는 시스템 글·도구 목록. 대화 중간에 바뀌면(업데이트, 표 추가 등)
    AI 가 앞에서 한 생각을 다시 쓸 수 없어 오류가 나므로, 같은 대화에서는 처음 것을 그대로 씀."""
    return {"system": SYSTEM + "\n\n" + schema_text(db_path, user, can_cost),
            "tools": TOOLS + [t["def"] for t in (extra_tools or {}).values()]}


def answer(db_path: str, history: list, question: str, user: dict, can_cost: bool, extra_tools: dict = None, progress=None,
           prefix: dict = None):
    """질문 하나에 답함. history = 이전 API 메시지들(그대로), prefix = 이 대화의 시스템 글·도구(처음 만든 것).
    → (새 history, 답 글, 쓴 조회 [(목적, sql)])."""
    extra_tools = extra_tools or {}
    prefix = prefix or make_prefix(db_path, user, can_cost, extra_tools)
    system = [{"type": "text", "text": prefix["system"], "cache_control": {"type": "ephemeral"}}]
    tools = prefix["tools"]
    msgs = list(history) + [{"role": "user", "content": f"(오늘: {datetime.now():%Y-%m-%d %a})\n{question}"}]
    used = []
    resp = None
    for _ in range(MAX_ROUNDS):
        # 스트리밍: 답 글자가 나오는 대로 화면에 보여 줌 (다 끝날 때까지 기다리지 않게)
        kw = dict(model=ai_mail.MODEL, max_tokens=16000,
                  betas=["server-side-fallback-2026-07-01", "thinking-binding-controls-2026-08-01"], fallbacks="default",
                  # 예전 대화의 생각 블록이 지금 대화와 안 맞으면(업데이트 전에 시작한 대화 등) 오류 대신 그 블록만 빼고 계속
                  thinking={"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
                  system=system, tools=tools, output_config={"effort": EFFORT}, messages=msgs,
                  cache_control={"type": "ephemeral"})     # 대화가 길어져도 앞부분은 캐시에서 읽어 빨리 시작
        try:
            mgr = _client().beta.messages.stream(**kw)
        except TypeError:          # 서버의 anthropic 패키지가 옛 버전이면 이 옵션이 없음
            kw.pop("cache_control")
            mgr = _client().beta.messages.stream(**kw)
        with mgr as st:
            partial = ""
            for ev in st:
                if ev.type == "text":
                    partial += ev.text
                    if progress:
                        progress(None, partial)
                elif ev.type == "content_block_start" and getattr(ev.content_block, "type", "") == "tool_use" and progress:
                    progress("자료를 찾는 중", None)
            resp = st.get_final_message()
        msgs.append({"role": "assistant", "content": _dump(resp.content)})
        if resp.stop_reason == "pause_turn":
            continue
        if resp.stop_reason != "tool_use":
            break
        results = []
        for b in resp.content:
            if b.type != "tool_use":
                continue
            inp = b.input if isinstance(b.input, dict) else {}
            if b.name == "run_sql":
                used.append((inp.get("purpose", ""), inp.get("sql", "")))
                if progress:
                    progress(inp.get("purpose") or "자료 조회 중", "")
                r = run_sql(db_path, inp.get("sql", ""), user, can_cost)
            elif b.name in extra_tools:
                used.append((inp.get("purpose", "") or b.name, json.dumps(inp, ensure_ascii=False)))
                try:
                    r = extra_tools[b.name]["run"](inp)
                except Exception as e:
                    r = {"error": str(e)}
            else:
                r = {"error": f"모르는 도구: {b.name}"}
            text = json.dumps(r, ensure_ascii=False, default=str)
            if len(text) > RESULT_MAX:
                text = text[:RESULT_MAX] + "…(결과가 너무 길어 잘렸습니다 — 조건을 좁히거나 집계하세요)"
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": text, **({"is_error": True} if "error" in r else {})})
        msgs.append({"role": "user", "content": results})
    final = "\n".join(b.text for b in (resp.content if resp else []) if b.type == "text").strip()
    if resp is not None and resp.stop_reason == "refusal":
        final = final or "이 질문에는 AI 가 답하지 않았습니다. 질문을 바꿔 보세요."
    elif resp is not None and resp.stop_reason == "tool_use":
        final = (final + "\n\n" if final else "") + "(조회를 너무 많이 해서 여기서 멈췄습니다. 질문을 좁혀 다시 물어봐 주세요.)"
    elif resp is not None and resp.stop_reason == "max_tokens":
        final = (final + "\n\n" if final else "") + "(답이 너무 길어 잘렸습니다.)"
    return msgs, final or "(답이 비어 있습니다.)", used


_RUNNING = set()
_LOCK = threading.Lock()


def start(job_key, fn):
    """같은 대화에서 동시에 두 개 돌지 않게."""
    with _LOCK:
        if job_key in _RUNNING:
            return False
        _RUNNING.add(job_key)

    def run():
        try:
            fn()
        finally:
            with _LOCK:
                _RUNNING.discard(job_key)
    threading.Thread(target=run, daemon=True).start()
    return True
