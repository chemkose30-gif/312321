"""Claude 로 메일 읽기: 해외(수입) 메일 한국어 번역 + 일정 후보 찾기.

TEAMHUB_ANTHROPIC_API_KEY (또는 ANTHROPIC_API_KEY) 가 있을 때만 쓴다. 없으면 mailin.py 의 규칙 방식만 쓴다.
번역할 때 제조사 제품명(예: Pineapple Flavouring Natural F13865, Hedione HC, Damascenone 937450)은 원문 그대로 둔다.
"""
import json
import os
import re

MODEL = os.getenv("TEAMHUB_AI_MODEL", "claude-opus-5-5")
# 설정 파일에 붙여 넣을 때 섞여 들어간 공백·따옴표·윈도우 줄 끝(\r)은 떼어 냄 (그대로면 '키가 맞지 않음')
API_KEY = (os.getenv("TEAMHUB_ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_API_KEY") or "").strip().strip("\"'").strip()

SYSTEM = """당신은 향료·화학 원료 수입 회사(이알씨)의 업무 비서입니다. 같은 건으로 주고받은 메일 쓰레드(한 통 이상, 오래된 것부터 시간순)를 읽고 JSON 으로 답합니다.
쓰레드 전체를 처음부터 끝까지 읽고, 앞 메일에만 나온 정보(품목, 수량, 공급사, B/L 등)도 활용합니다.

1) translation: 가장 최근 메일이 한국어가 아니면(영어·중국어 등 해외 공급사·포워더 메일) 그 메일 본문을 자연스러운 한국어 업무 문체로 번역합니다.
   - 제조사 제품명·품목명·제품 코드(예: "Pineapple Flavouring Natural F13865", "Hedione HC", "Damascenone 937450", "cis-3-Hexenyl acetate"),
     회사명, 사람 이름, B/L·컨테이너·인보이스 번호, 선박명, 항구명, 숫자·단위는 번역하지 말고 원문 그대로 둡니다.
   - 서명, 법적 고지문, 이전 메일 인용(회신 기록)은 번역하지 않고 생략합니다.
   - 메일이 이미 한국어면 빈 문자열("")로 둡니다.
2) schedules: 쓰레드 전체 기준으로 지금 유효한 최신 일정만 뽑습니다 (취소·변경 전 날짜, 이미 지난 날짜, 메일 발송일은 제외).
   - 같은 일정이 나중 메일에서 바뀌었으면(예: ETA 10/12 → 10/15 연기) 바뀐 날짜를 date 에, 이전 날짜를 prev_date 에 넣습니다. 바뀐 적 없으면 prev_date 는 "".
   - kind: "ship"(입고·선적·도착·통관 — ETA/ETD 등), "event"(미팅·방문·통화 약속), "task"(납기·회신·제출 기한)
   - date: YYYY-MM-DD (연도가 없으면 메일 발송일 기준으로 가장 가까운 앞날짜), time: "HH:MM" 또는 ""
   - label: 짧은 구분 (예: "ETA 부산", "ETD", "통관", "미팅", "납기")
   - title: 등록할 제목 (한국어, 제품명은 원문). 입고는 "품목명 수량" 형태 (예: "Vanillin 500kg")
   - item / qty / unit / supplier / bl_no: 입고(ship)일 때 아는 만큼 (모르면 "" 또는 0)
   - context: 근거가 된 원문 문장 (짧게)
3) summary: 쓰레드 전체 진행 상황을 한국어 1~2문장으로 요약 (예: "Vanillin 500kg 발주 → 선적 완료, 부산 ETA 10/12에서 10/15로 연기").
4) topic: 이 쓰레드의 업무 분류 하나 — "import"(이미 움직이는 수입 화물: 선적·B/L·ETA·통관·운송·특송 — 운임 문의·견적은 freight), "freight"(포워더에게 묻는 해상·항공 운임 문의·견적),
   "overseas"(해외 공급사·해외 거래처와의 영업 연락 — 가격·오퍼·계약·제품 문의),
   "order"(국내 거래처의 발주·주문·견적 문의), "finance"(결제·송금·계산서·미수), "quality"(샘플·COA·MSDS·규격·인증·클레임), "etc"(그 밖)"""

SCHEMA = {
    "type": "object",
    "properties": {
        "translation": {"type": "string"},
        "summary": {"type": "string"},
        "topic": {"type": "string", "enum": ["import", "freight", "overseas", "order", "finance", "quality", "etc"]},
        "schedules": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["ship", "event", "task"]},
                "date": {"type": "string"},
                "time": {"type": "string"},
                "label": {"type": "string"},
                "title": {"type": "string"},
                "item": {"type": "string"},
                "qty": {"type": "number"},
                "unit": {"type": "string"},
                "supplier": {"type": "string"},
                "bl_no": {"type": "string"},
                "context": {"type": "string"},
                "prev_date": {"type": "string"},
            },
            "required": ["kind", "date", "time", "label", "title", "item", "qty", "unit", "supplier", "bl_no", "context",
                         "prev_date"],
            "additionalProperties": False,
        }},
    },
    "required": ["translation", "summary", "schedules", "topic"],
    "additionalProperties": False,
}

_client = None


def enabled() -> bool:
    return bool(API_KEY)


def is_foreign(text: str) -> bool:
    letters = re.findall(r"[A-Za-z가-힣一-鿿]", text[:4000])
    if len(letters) < 20:
        return False
    return sum(1 for ch in letters if "가" <= ch <= "힣") / len(letters) < 0.2


def thread_text(messages: list, limit: int = 80000) -> str:
    """[{from, sent_at, subject, body}] (오래된 것부터) → AI 에 줄 글.
    너무 길면 오래된 메일부터 앞부분만 남기고, 그래도 길면 가장 오래된 것부터 뺀다 (최신 메일은 항상 전부)."""
    parts = [f"=== 메일 {i + 1}/{len(messages)} · 보낸 사람: {m['from']} · 발송일: {m['sent_at']} · 제목: {m['subject']} ===\n{m['body']}"
             for i, m in enumerate(messages)]
    for k in range(len(parts) - 1):
        if sum(map(len, parts)) <= limit:
            break
        if len(parts[k]) > 2000:
            parts[k] = parts[k][:2000] + "\n…(이하 생략)"
    while len(parts) > 1 and sum(map(len, parts)) > limit:
        parts.pop(0)
    return "\n\n".join(parts)


def analyze(subject: str, sender: str, sent_at: str, text: str) -> dict:
    """→ {"translation", "summary", "schedules"} . 실패하면 예외. text 는 쓰레드 전체(thread_text)."""
    global _client
    import anthropic
    if _client is None:
        _client = anthropic.Anthropic(api_key=API_KEY, timeout=120.0)
    body = text if len(text) <= 100000 else text[-100000:]
    response = _client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=SYSTEM,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content":
                   f"가장 최근 메일 — 보낸 사람: {sender} / 발송일: {sent_at} / 제목: {subject}\n\n쓰레드:\n{body}"}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("AI 가 이 메일 처리를 거절했습니다.")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("메일이 너무 길어 끝까지 처리하지 못했습니다.")
    text_out = next((b.text for b in response.content if b.type == "text"), "")
    return json.loads(text_out)


def to_candidates(result: dict) -> list:
    """AI 결과 → mailin 후보 형식 (화면에서 쓰는 모양)"""
    out = []
    for s in result.get("schedules") or []:
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", s.get("date", "")):
            continue
        t = s.get("time") or None
        if t and not re.match(r"^\d{2}:\d{2}$", t):
            t = None
        out.append({"kind": s["kind"], "date": s["date"], "time": t, "label": s.get("label", "")[:20],
                    "context": s.get("context", "")[:160], "bl_no": s.get("bl_no", ""), "title": s.get("title", ""),
                    "item": s.get("item", ""), "qty": s.get("qty") or 0, "unit": s.get("unit", ""),
                    "supplier": s.get("supplier", ""), "prev_date": s.get("prev_date", "") if re.match(
                        r"^\d{4}-\d{2}-\d{2}$", s.get("prev_date", "")) else "", "ai": True})
    return out[:12]


# ---- 수입 통관 정산서·청구서(스캔 PDF 포함) → 원가계산서 입력값
COST_SYSTEM = """당신은 향료·화학 원료 수입 회사(이알씨/켐코스)의 회계 비서입니다. 수입 한 건의 서류 묶음(관세사 정산서, 통관 예상경비 청구서,
수입신고필증, 포워더 인보이스, 창고·운송·하역 세금계산서, 납부서, 송금 내역 등 — 스캔본일 수 있음)을 읽고 원가계산서 입력값을 JSON 으로 뽑습니다.
- doc_type: 관세사 서류의 제목 — "정산서"(실제 쓴 비용 정산) / "청구서"(통관 예상경비 청구) / 둘 다 아니면 "" (첫 서류 기준).
- importer: 수입자(납세의무자) 회사 이름 (예: "주식회사 이알씨", "주식회사 켐코스").
- supplier: 해외 공급사 짧은 이름 (예: JIAXING SUNLONG INDUSTRIAL & TRADING → "Sunlong"). mode: "Sea" / "Air" / "Fedex" / "UPS" / "DHL" / "Courier".
- FedEx·UPS·DHL 특송 건에는 관세사 정산서가 없습니다. 특송사 청구서(인보이스·세금계산서)에 적힌 운임(Freight Charge), 통관·대납 수수료 등을
  fees 로, 관세는 items 의 duty 로 넣으세요 (수입 부가세는 넣지 않음). mode 는 그 특송사 이름.
- invoice: 공급사 인보이스 번호(없으면 ""). bl_no: B/L 번호. currency: 결제 통화(USD 등).
- customs_date: 수입신고 수리일(통관일) YYYY-MM-DD. customs_rate: 수입신고필증의 환율.
- remit_date / remit_rate: 공급사에 대금을 송금한 날·환율이 서류에 있으면 (없으면 "" / 0).
- items: 품목마다 — item(제품명 원문), qty(순중량 kg 합계, 같은 품목은 합침), unit_fx(외화 단가/kg), duty(그 품목 관세 원, 부가세 아님),
  stamp_food(식품검역 인지대 원), stamp_chem(화학물질 인지대 원).
- fees: 통관·물류 비용을 **부가세를 뺀 공급가액**으로, 서류에 나온 항목별로. 이름은 가능하면 이 표준 이름을 씀:
  송금수수료, 송금전신료, Wharfage, T.H.C, CFS Charge, Container Cleaning, Document Fee, B.A.F, C.A.F, C.R.C, E.B.S, E.R.S, Low Sulfur Surcharge,
  PSS, Handling Charge, Drayage, Freight Charge, 창고료, 운송료, 취급수수료, 통관수수료.
  - 송금수수료(은행 송금 수수료)와 송금전신료(전신료)는 다른 항목입니다 — 둘 다 있으면 따로 적으세요.
  - Freight Charge(해상·항공 운임, O/F, A/F): FOB·EXW 건처럼 운임을 우리가 포워더에게 내면 서류에 나옴 — 있으면 반드시 넣으세요.
    공급사 인보이스가 같이 있고 상품 금액과 따로 Freight(운임)·Insurance(보험료)가 적혀 있으면 그것도 넣습니다.
    정산서와 인보이스에 같은 운임이 둘 다 있으면 한 번만 넣으세요.
  - 외화로 낸 비용(보험료 Insurance, 항공운임 Air Freight, 해상운임 등 USD·EUR 로 적힌 것): amount_fx 에 외화 금액(결제 통화 그대로),
    amount 에는 0 — 원화는 원가계산서에서 송금환율로 계산합니다. 원화로 낸 비용은 amount 에 원화, amount_fx 는 0.
    unit_fx 는 운임을 뺀 상품 단가입니다.
  - 포워더 인보이스에 항목이 나뉘어 있으면 나눠서 적고, 같은 비용을 두 번 적지 마세요
    (정산서 합계 = 세금계산서들의 합 — 세금계산서 기준으로 한 번씩만).
  - 관세·부가가치세(수입 부가세)·미수금·입금액은 fees 가 아닙니다.
- 수입신고필증·수입세금계산서가 있으면: decl_no(수입신고번호), decl_date(신고일 YYYY-MM-DD), customs_office(세관 이름, 예: "부산세관", "인천공항세관"),
  tax_base(수입세금계산서 공급가액 = 과세표준, 원), import_vat(수입 부가가치세, 원), pay_amount_fx(결제금액 외화 합계, 예: CFR-USD-29,000 → 29000),
  invoice_date(공급사 인보이스 날짜 YYYY-MM-DD, 없으면 ""). 없으면 "" / 0.
- notes: 확인이 필요한 점 한두 줄 (예: "송금 환율 없음 — 신고 환율로 대신", "통관수수료 부가세 별도 금액 추정")."""

COST_SCHEMA = {
    "type": "object",
    "properties": {
        "importer": {"type": "string"}, "supplier": {"type": "string"}, "mode": {"type": "string"}, "invoice": {"type": "string"}, "bl_no": {"type": "string"},
        "currency": {"type": "string"}, "customs_date": {"type": "string"}, "customs_rate": {"type": "number"},
        "remit_date": {"type": "string"}, "remit_rate": {"type": "number"},
        "items": {"type": "array", "items": {"type": "object", "properties": {
            "item": {"type": "string"}, "qty": {"type": "number"}, "unit_fx": {"type": "number"}, "duty": {"type": "number"},
            "stamp_food": {"type": "number"}, "stamp_chem": {"type": "number"}},
            "required": ["item", "qty", "unit_fx", "duty", "stamp_food", "stamp_chem"], "additionalProperties": False}},
        "fees": {"type": "array", "items": {"type": "object", "properties": {"name": {"type": "string"}, "amount": {"type": "number"},
                                                                             "amount_fx": {"type": "number"}},
                                            "required": ["name", "amount", "amount_fx"], "additionalProperties": False}},
        "notes": {"type": "string"},
        "decl_no": {"type": "string"}, "decl_date": {"type": "string"}, "customs_office": {"type": "string"},
        "tax_base": {"type": "number"}, "import_vat": {"type": "number"}, "pay_amount_fx": {"type": "number"},
        "invoice_date": {"type": "string"}, "doc_type": {"type": "string"},
    },
    "required": ["importer", "supplier", "mode", "invoice", "bl_no", "currency", "customs_date", "customs_rate", "remit_date", "remit_rate",
                 "items", "fees", "notes", "decl_no", "decl_date", "customs_office", "tax_base", "import_vat", "pay_amount_fx",
                 "invoice_date", "doc_type"],
    "additionalProperties": False,
}


def extract_costs(blocks: list) -> dict:
    """정산서·청구서 묶음(PDF·사진 블록) → COST_SCHEMA 결과."""
    global _client
    import anthropic
    if _client is None:
        _client = anthropic.Anthropic(api_key=API_KEY, timeout=300.0)
    response = _client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=COST_SYSTEM,
        output_config={"effort": "medium", "format": {"type": "json_schema", "schema": COST_SCHEMA}},
        messages=[{"role": "user", "content": list(blocks) + [{"type": "text", "text": "이 수입 건의 원가계산서 입력값을 뽑아 주세요."}]}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("AI 가 이 서류 처리를 거절했습니다.")
    if response.stop_reason == "max_tokens":
        raise RuntimeError("서류가 너무 길어 끝까지 읽지 못했습니다.")
    r = json.loads(next((b.text for b in response.content if b.type == "text"), "{}"))
    for f in r.get("fees") or []:
        f["name"] = fee_name(f.get("name") or "")
    return r


def fee_name(n: str) -> str:
    """통관수수료 항목 이름 바로잡기: '송금 전심료'(오타)·'송금전신 료' → '송금전신료'."""
    if re.search(r"송\s*금\s*전\s*[심신]\s*료", n or ""):
        return "송금전신료"
    return (n or "").strip()


IMPDOC_SYSTEM = """당신은 향료·화학 원료 수입 회사(이알씨/켐코스)의 회계 비서입니다. 수입관리대장에 적을 서류 한 건(PDF·스캔본)을 읽고 JSON 으로 답합니다.
- doc_type: 서류 종류 — "invoice"(공급사 인보이스·Proforma), "remittance"(은행 외국환거래계산서·해외송금 확인서·송금증),
  "import_declaration"(수입신고필증), "tax_invoice"(세관 수입세금계산서), "settlement"(관세사 통관 정산서·청구서), "other"(그 밖).
- importer: 수입자/송금인 회사 (예: "주식회사 이알씨"). supplier: 해외 공급사 짧은 이름 — 도시·지역 이름과 Co./Ltd./Chemical 같은 말은 빼고
  회사 고유 이름만 (예: JIAXING SUNLONG INDUSTRIAL & TRADING → "Sunlong", NANJING CRECLE CO.,LTD → "Crecle",
  ZHENGZHOU YIBANG INDUSTRY → "Yibang", Firmenich SA → "Firmenich"). 송금증이면 수취인(Beneficiary).
- invoice_no / invoice_date(YYYY-MM-DD): 공급사 인보이스 번호·날짜 (송금증·신고필증에 적혀 있어도 채움, 여러 개면 쉼표로).
- currency, amount_fx: 외화 금액 (인보이스 합계, 송금 외화 금액, 신고필증 결제금액).
- remit_date(YYYY-MM-DD) / remit_rate / remit_krw: 송금일·적용 환율·원화 금액 (송금증만).
- bl_no: B/L 또는 AWB 번호. decl_no / decl_date(YYYY-MM-DD): 수입신고번호·신고일. customs_office: 세관 이름 (예: "부산세관", "인천공항세관").
- tax_base: 수입세금계산서 공급가액(과세표준, 원), import_vat: 수입 부가가치세(원), tax_date: 수입세금계산서 작성일자(YYYY-MM-DD).
- 없는 값은 "" 또는 0. notes: 확인이 필요한 점 한 줄."""

IMPDOC_SCHEMA = {
    "type": "object",
    "properties": {k: {"type": "number"} if k in ("amount_fx", "remit_rate", "remit_krw", "tax_base", "import_vat") else {"type": "string"}
                   for k in ("doc_type", "importer", "supplier", "invoice_no", "invoice_date", "currency", "amount_fx", "remit_date",
                             "remit_rate", "remit_krw", "bl_no", "decl_no", "decl_date", "customs_office", "tax_base", "import_vat",
                             "tax_date", "notes")},
    "required": ["doc_type", "importer", "supplier", "invoice_no", "invoice_date", "currency", "amount_fx", "remit_date", "remit_rate",
                 "remit_krw", "bl_no", "decl_no", "decl_date", "customs_office", "tax_base", "import_vat", "tax_date", "notes"],
    "additionalProperties": False,
}


def extract_import_doc(blocks: list) -> dict:
    """수입 서류 한 건(인보이스·송금증·수입신고필증·수입세금계산서·정산서) → IMPDOC_SCHEMA 결과."""
    global _client
    import anthropic
    if _client is None:
        _client = anthropic.Anthropic(api_key=API_KEY, timeout=300.0)
    response = _client.beta.messages.create(
        model=MODEL,
        max_tokens=4000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=IMPDOC_SYSTEM,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": IMPDOC_SCHEMA}},
        messages=[{"role": "user", "content": list(blocks) + [{"type": "text", "text": "이 서류에서 수입관리대장에 적을 값을 뽑아 주세요."}]}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("AI 가 이 서류 처리를 거절했습니다.")
    return json.loads(next((b.text for b in response.content if b.type == "text"), "{}"))


# ---------------------------------------------------------------- 카톡 발주방 화면 읽기
# 화면 글자 옮기기·발주 고르기는 쉬운 일이라 기본은 Sonnet (Opus 의 절반 값)
KAKAO_MODEL = os.getenv("TEAMHUB_KAKAO_MODEL", "claude-sonnet-5-5")
KAKAO_MODELS = {"claude-sonnet-5-5": "Sonnet (추천)", "claude-opus-5-5": "Opus (가장 정확·2배 값)", "claude-haiku-5-5": "Haiku (아주 쌈·덜 정확)"}
KAKAO_SYSTEM = """당신은 향료·화학 원료 회사(이알씨)의 업무 비서입니다. PC 카카오톡 단체방 화면 캡처를 받습니다.
화면에 보이는 메시지를 위에서 아래 순서로 모두 읽어 JSON 으로 답합니다.
- messages: 화면에 보이는 말풍선 하나하나. 창 가장자리에 걸려 글자가 실제로 잘린 말풍선만 빼고, 글자가 끝까지 보이면
  맨 아래 말풍선이라도 꼭 넣습니다 (새 발주는 대개 맨 아래에 있습니다). 위쪽 공지 띠(📢)는 메시지가 아닙니다.
  - sender: 보낸 사람 이름 (내가 보낸 오른쪽 노란 말풍선은 "나")
  - date: 화면의 날짜 구분선 기준 YYYY-MM-DD (보이지 않으면 오늘 날짜 today)
  - time: 말풍선 옆 시각을 24시간 "HH:MM" 으로 (오후 2:05 → "14:05"). 안 보이면 같은 사람의 다음 시각
  - text: 말풍선 글자 그대로 (사진이면 "[사진] " 뒤에 사진 속 글자 요약)
  - is_order: 발주·주문·출고 요청이면 true — 거래처가 직접 주문한 말뿐 아니라, 누가(나 포함) 방에 거래처 발주를 전달·정리해
    올린 메시지도 true. 예: "삼미푸드웰 발주 (납기 12/15)\n1) AITC_5kg\n현재고_0kg\n수입중 차주 500kg 입항\n\n납기 늦어진다고 전달하였습니다" → true,
    customer "삼미푸드웰", items [{name "AITC", qty 5, unit "kg"}], due 12/15, note "현재고 0kg, 수입중 차주 500kg 입항, 납기 지연 전달함".
    또 예: "고려F&F 발주 (발주 : 12월10일 / 납기 : 12월15일)\n1) Benzaldehyde (10kg *2) 20kg (Vidara) 250326 _식향\n(출고 후 재고_ 140kg)" → true,
    customer "고려F&F", items [{name "Benzaldehyde (Vidara) 250326 식향", qty 20, unit "kg"}], due 납기일(발주일 아님), note "10kg x2, 출고 후 재고 140kg".
    진행 상황·재고·전달 내용이 함께 적혀 있어도 발주이고, 그 내용은 note 에 짧게 넣습니다. 품목이 여러 줄(1) 2) 3)…)이면 items 에 모두 넣습니다.
    "발주", "주문", "출고", "납품", "보내주세요", 품목+수량 목록이 있으면 발주로 봅니다. 단순 대화·문의·인사·확인 답장("네 확인했습니다")은 false
  - order: is_order 일 때만 — customer(발주처·납품처 — "OO 발주" 의 OO, 모르면 방 이름), items[{name(품목명 원문 — "AITC_5kg" 처럼 붙어 있으면 이름과 수량을 나눔), qty(숫자), unit(kg·g·L·ea·drum 등)}],
    due(납기·출고 희망일 YYYY-MM-DD, 없으면 ""), address(납품 주소, 없으면 ""), note(그 밖의 요청 짧게)
    is_order 가 false 면 customer "" , items [], due "", address "", note ""
품목명·회사명·숫자는 바꾸지 말고 화면 그대로 적습니다."""

KAKAO_SCHEMA = {
    "type": "object",
    "properties": {"messages": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "sender": {"type": "string"}, "date": {"type": "string"}, "time": {"type": "string"},
            "text": {"type": "string"}, "is_order": {"type": "boolean"},
            "order": {"type": "object", "properties": {
                "customer": {"type": "string"}, "due": {"type": "string"}, "address": {"type": "string"},
                "note": {"type": "string"},
                "items": {"type": "array", "items": {"type": "object", "properties": {
                    "name": {"type": "string"}, "qty": {"type": "number"}, "unit": {"type": "string"}},
                    "required": ["name", "qty", "unit"], "additionalProperties": False}}},
                "required": ["customer", "items", "due", "address", "note"], "additionalProperties": False},
        },
        "required": ["sender", "date", "time", "text", "is_order", "order"], "additionalProperties": False}}},
    "required": ["messages"],
    "additionalProperties": False,
}


def extract_kakao(png: bytes, room: str, today: str, model: str = "") -> list:
    """카톡방 화면 캡처(PNG) → 메시지 목록."""
    global _client
    import base64
    import anthropic
    if _client is None:
        _client = anthropic.Anthropic(api_key=API_KEY, timeout=300.0)
    response = _client.beta.messages.create(
        model=model or KAKAO_MODEL,
        max_tokens=6000,
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        system=KAKAO_SYSTEM,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": KAKAO_SCHEMA}},
        messages=[{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(png).decode()}},
            {"type": "text", "text": f"방 이름: {room}\ntoday: {today}\n이 화면의 메시지를 읽어 주세요."}]}],
    )
    if response.stop_reason == "refusal":
        raise RuntimeError("AI 가 이 화면 처리를 거절했습니다.")
    return json.loads(next((b.text for b in response.content if b.type == "text"), "{}")).get("messages", [])
