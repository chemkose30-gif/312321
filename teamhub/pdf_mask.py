"""PDF → 그림 '값 가리기': 수입신고필증(UNI-PASS)·수입식품 수입신고확인증의 값 칸을 흰색으로 지움.

두 서류 모두 정해진 양식(A4, 같은 칸 위치)이라 칸 위치로 정함.
- 수입신고필증: 표 안의 값은 모두 지우고, 남길 칸(신고일·품명·거래품명·상표·모델규격·세번부호·C/S검사·원산지·
  수입요건 서류명·무역거래처·국내도착항·적출국·세관기재란·접수일시·수리일자·발행번호)만 남김.
  품목 칸(란)은 쪽마다 위치가 달라 '란번호/총란수' 글자를 기준으로 찾음.
- 수입신고확인증: 접수번호·발급번호·처리부서·총수량·순중량·과세가격·화물관리번호·B/L 과 제품명세의 수량·금액 칸을 지움.
좌표는 PDF 포인트(왼쪽 아래가 0), A4(595×842) 기준.
"""
import ctypes
import re

A4 = (595.28, 841.89)

# 필증 품목 칸: '란번호' 글자 아래쪽 y 를 0 으로 한 상대 위치 (x0, dy0, x1, dy1) — 남길 칸
ITEM_KEEP = [
    (112, -1, 240, 10),      # (란번호/총란수 : 001/004)
    (112, -25, 545, -2),     # 품명 · 상표 · 거래품명
    (52, -75, 187, -43),     # 모델·규격
    (135, -122, 190, -109),  # 세번부호
    (368, -122, 383, -109),  # C/S검사 (S)
    (368, -147, 412, -134),  # 원산지
    (128, -172, 330, -160),  # 수입요건 서류명 (번호는 지움)
]
ITEM_SPAN = (-245, 12)        # 품목 한 칸의 세로 범위 (이 안의 값은 위 칸 말고 모두 지움)

# 필증 쪽 전체에서 남길 칸 (x0, y0, x1, y1)
PAGE_KEEP = [
    (0, 752, 600, 842),      # (갑 지)·처리기간
    (160, 729, 252, 744),    # 신고일
    (0, 0, 290, 108),        # 아래 발행번호·안내문
    (0, 0, 600, 93),         # 안내문
]
GAP_KEEP = [                 # 갑지에만 있는 칸
    (398, 632, 472, 657),    # 국내도착항 (ICN 인천공항)
    (410, 620, 446, 633),    # 적출국
    (116, 604, 292, 616),    # 무역거래처 (첫 줄)
    (338, 150, 545, 246),    # 세관기재란
    (360, 128, 430, 141),    # 접수일시
    (485, 128, 535, 141),    # 수리일자
]

# 수입신고확인증에서 지울 칸
CONF_MASK = [
    (415, 738, 545, 770),    # 처리부서·연락처 값
    (178, 713, 352, 728),    # 접수번호
    (178, 693, 352, 708),    # 발급번호
    (178, 495, 352, 511),    # 총수량
    (420, 495, 545, 511),    # 순중량
    (178, 475, 352, 491),    # 과세가격
    (178, 455, 352, 471),    # 화물관리번호
    (420, 455, 545, 471),    # B/L
    (165, 203, 445, 236),    # 제품명세: 화물관리번호·수량·순중량·과세가격
]


def _objs(page, textpage):
    import pypdfium2.raw as R
    out = []
    for o in page.get_objects():
        if o.type != R.FPDF_PAGEOBJ_TEXT:
            continue
        n = R.FPDFTextObj_GetText(o.raw, textpage.raw, None, 0)
        buf = (ctypes.c_ushort * max(n, 1))()
        R.FPDFTextObj_GetText(o.raw, textpage.raw, buf, n)
        t = bytes(buf).decode("utf-16-le", "ignore").replace("\x00", "")   # 같은 글자를 두 번 그린 것(글자 못 읽음)도 지울 대상
        l, b, r, tp = (ctypes.c_float() for _ in range(4))
        R.FPDFPageObj_GetBounds(o.raw, l, b, r, tp)
        out.append({"obj": o, "t": t, "mode": R.FPDFTextObj_GetTextRenderMode(o.raw),
                    "x0": l.value, "y0": b.value, "x1": r.value, "y1": tp.value})
    return out


def _inside(o, box):
    cx, cy = (o["x0"] + o["x1"]) / 2, (o["y0"] + o["y1"]) / 2
    return box[0] <= cx <= box[2] and box[1] <= cy <= box[3]


def doc_kind(text: str) -> str:
    t = text.replace(" ", "")
    if "수입신고필증" in t:            # 필증 안에도 '수입식품등의 수입신고확인증'(수입요건) 글자가 있어 필증을 먼저
        return "decl"
    if "수입신고확인증" in t and "수입식품" in t:
        return "conf"
    return ""


def _norm(page, textpage):
    """글자 객체 + A4 좌표로 맞춘 사본."""
    w, h = page.get_size()
    sx, sy = w / A4[0], h / A4[1]
    objs = _objs(page, textpage)
    norm = [{**o, "x0": o["x0"] / sx, "x1": o["x1"] / sx, "y0": o["y0"] / sy, "y1": o["y1"] / sy} for o in objs]
    return objs, norm


def _text_in(norm, box, mode0=True) -> str:
    ns = sorted((n for n in norm if (not mode0 or n["mode"] != 2) and _inside(n, box)), key=lambda n: -(n["y0"] + n["y1"]))
    lines = []                       # 여러 줄이면 줄마다 (위에서 아래로) 왼쪽부터
    for n in ns:
        cy = (n["y0"] + n["y1"]) / 2
        if lines and abs(lines[-1][0] - cy) < 2.5:
            lines[-1][1].append(n)
        else:
            lines.append([cy, [n]])
    txt = " ".join("".join(n["t"] for n in sorted(l, key=lambda n: n["x0"])) for _, l in lines)
    return re.sub(r"\s+", " ", txt).strip()


def _anchors(norm) -> list:
    """'란번호/총란수' 줄의 y (위에서 아래 순서)."""
    lines = []                       # 글자가 한 자씩 따로 있어서 같은 줄끼리 이어 붙여 '란번호' 찾기
    for n in sorted(norm, key=lambda x: x["y0"]):
        if lines and abs(lines[-1][0]["y0"] - n["y0"]) < 2:
            lines[-1].append(n)
        else:
            lines.append([n])
    a = [min(x["y0"] for x in ns) for ns in lines
         if "란번호" in "".join(x["t"] for x in sorted(ns, key=lambda x: x["x0"])).replace(" ", "")]
    return sorted(a, reverse=True)


def _block_bottom(norm) -> float:
    """품목 칸이 끝나는 y — 갑지는 '결제금액' 줄 위, 나머지 쪽은 발행번호 위."""
    ys = [n["y1"] for n in norm if n["mode"] == 2 and n["t"].strip() in ("결", "제") and 200 < n["y0"] < 400]
    return (max(ys) + 4) if ys else 108


_USE_FOOD = re.compile(r"EDIBLE|FOOD|FLAVOU?R", re.I)
_USE_COS = re.compile(r"INDUSTR|COSMETIC|FRAGRANCE|PERFUM|SOAP|DETERGENT", re.I)
_FOR_TAIL = re.compile(r"\s+(FOR|USE)\b.*$", re.I)


def decl_items(page) -> list:
    """필증 한 쪽의 품목들: [{no, name, use('식향'/'향장'/''), span=(위 y, 아래 y)}] (A4 좌표)."""
    tp = page.get_textpage()
    _, norm = _norm(page, tp)
    tp.close()
    anchors = _anchors(norm)
    bottom = _block_bottom(norm)
    out = []
    for i, a in enumerate(anchors):
        low = anchors[i + 1] + 12 if i + 1 < len(anchors) else bottom
        no = re.search(r"(\d{3})\s*/\s*\d{3}", _text_in(norm, (150, a - 3, 260, a + 12), mode0=False))
        trade = _text_in(norm, (110, a - 27, 560, a - 15))          # 거래품명
        item = _text_in(norm, (110, a - 14, 330, a - 2))            # 품명
        spec = _text_in(norm, (52, a - 80, 190, a - 40))            # 모델·규격
        name = _FOR_TAIL.sub("", trade).strip() or _FOR_TAIL.sub("", item).strip()
        blob = " ".join([trade, spec])
        use = "식향" if _USE_FOOD.search(blob) else "향장" if _USE_COS.search(blob) else ""
        blob = _text_in(norm, (0, low, 600, a + 12), mode0=True)     # 이 품목 칸의 값 전부 (CAS·Lot 찾기용)
        out.append({"no": no.group(1) if no else str(i + 1), "name": name, "use": use, "span": (a + 12, low),
                    "spec": spec, "blob": blob})
    return out


def conf_name(page) -> str:
    tp = page.get_textpage()
    _, norm = _norm(page, tp)
    tp.close()
    return _text_in(norm, (178, 518, 352, 548))


def conf_info(page) -> dict:
    """확인증 한 쪽: 제품명·B/L·쪽 글자 전부."""
    tp = page.get_textpage()
    _, norm = _norm(page, tp)
    tp.close()
    return {"name": _text_in(norm, (178, 518, 352, 548)), "bl": _text_in(norm, (420, 455, 545, 471)),
            "blob": _text_in(norm, (0, 0, 600, 842))}


def mask_boxes(page, textpage, kind: str, mask: bool = True, hide_spans=()) -> list:
    """이 쪽에서 지울 값 글자들. hide_spans: 이 세로 범위(A4 y 위, 아래)의 값은 남길 칸이라도 모두 지움(다른 품목 빼기)."""
    objs, norm = _norm(page, textpage)
    hide = []
    if kind == "conf" and mask:
        hide = [o for o, n in zip(objs, norm) if n["mode"] != 2 and any(_inside(n, b) for b in CONF_MASK)]
    elif kind == "decl":
        anchors = _anchors(norm)
        first = "갑" in "".join(n["t"] for n in norm if n["y0"] > 770)
        keep = PAGE_KEEP + (GAP_KEEP if first else [])
        for a in anchors:
            keep += [(x0, a + d0, x1, a + d1) for x0, d0, x1, d1 in ITEM_KEEP]
        top = 752
        for o, n in zip(objs, norm):
            if n["mode"] == 2:          # 칸 이름(굵은 글씨)은 그대로
                continue
            cy = (n["y0"] + n["y1"]) / 2
            if any(lo < cy <= hi for hi, lo in hide_spans):
                hide.append(o)
            elif mask and not (cy > top or any(_inside(n, b) for b in keep)):
                hide.append(o)
    return hide


def render_masked(page, scale: float, kind: str, mask: bool = True, hide_spans=()):
    """값 글자를 쪽에서 빼고(배경 무늬·선은 그대로) 그림으로 → PIL 그림. (쪽 내용이 바뀌므로 다시 쓸 쪽이면 문서를 새로 열 것)"""
    if kind:
        tp = page.get_textpage()
        hide = mask_boxes(page, tp, kind, mask, hide_spans)
        tp.close()
        for o in hide:
            page.remove_obj(o["obj"])
        if hide:
            page.gen_content()
    return page.render(scale=scale).to_pil()


def safe_name(s: str) -> str:
    s = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "-", s).strip(" .")
    return s[:120] or "제품"


def split_plan(pdf, idx) -> list:
    """필증을 품목별로 나눌 계획: [(파일 이름, 쪽 번호, 지울 범위들)].
    품목이 여러 개면 맨 앞에 품목을 모두 비운 갑지 한 장."""
    per_page = [(i, decl_items(pdf[i])) for i in idx]
    items = [(i, it) for i, its in per_page for it in its]
    plan, used = [], {}

    def uniq(n):
        used[n] = used.get(n, 0) + 1
        return n if used[n] == 1 else f"{n} {used[n]}"

    if len(items) > 1 and 0 in idx:
        plan.append((uniq("수입신고필증_갑지"), 0, [it["span"] for it in dict(per_page).get(0, [])]))
    for i, it in items:
        others = [o["span"] for o in dict(per_page)[i] if o is not it]
        nm = "수입신고필증_" + safe_name(it["name"] or f"품목{it['no']}") + (f" ({it['use']})" if it["use"] else "")
        plan.append((uniq(nm), i, others))
    return plan
