"""PDF → 그림 '값 가리기': 수입신고필증(UNI-PASS)·수입식품 수입신고확인증의 값 칸을 흰색으로 지움.

두 서류 모두 정해진 양식(A4, 같은 칸 위치)이라 칸 위치로 정함.
- 수입신고필증: 표 안의 값은 모두 지우고, 남길 칸(신고일·품명·거래품명·상표·모델규격·세번부호·C/S검사·원산지·
  수입요건 서류명·무역거래처·국내도착항·적출국·세관기재란·접수일시·수리일자·발행번호)만 남김.
  품목 칸(란)은 쪽마다 위치가 달라 '란번호/총란수' 글자를 기준으로 찾음.
- 수입신고확인증: 접수번호·발급번호·처리부서·총수량·순중량·과세가격·화물관리번호·B/L 과 제품명세의 수량·금액 칸을 지움.
좌표는 PDF 포인트(왼쪽 아래가 0), A4(595×842) 기준.
"""
import ctypes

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


def mask_boxes(page, textpage, kind: str) -> list:
    """이 쪽에서 지울 값 글자들."""
    w, h = page.get_size()
    sx, sy = w / A4[0], h / A4[1]
    objs = _objs(page, textpage)
    for o in objs:   # A4 가 아니면 A4 좌표로 맞춰서 비교
        o["ax0"], o["ax1"], o["ay0"], o["ay1"] = o["x0"] / sx, o["x1"] / sx, o["y0"] / sy, o["y1"] / sy
    norm = [{**o, "x0": o["ax0"], "x1": o["ax1"], "y0": o["ay0"], "y1": o["ay1"]} for o in objs]
    hide = []
    if kind == "conf":
        hide = [o for o, n in zip(objs, norm) if n["mode"] != 2 and any(_inside(n, b) for b in CONF_MASK)]
    elif kind == "decl":
        lines = []                       # 글자가 한 자씩 따로 있어서 같은 줄끼리 이어 붙여 '란번호' 찾기
        for n in sorted(norm, key=lambda x: x["y0"]):
            if lines and abs(lines[-1][0]["y0"] - n["y0"]) < 2:
                lines[-1].append(n)
            else:
                lines.append([n])
        anchors = [min(x["y0"] for x in ns) for ns in lines
                   if "란번호" in "".join(x["t"] for x in sorted(ns, key=lambda x: x["x0"])).replace(" ", "")]
        first = "갑" in "".join(n["t"] for n in norm if n["y0"] > 770)
        keep = PAGE_KEEP + (GAP_KEEP if first else [])
        for a in anchors:
            keep += [(x0, a + d0, x1, a + d1) for x0, d0, x1, d1 in ITEM_KEEP]
        top = 752
        for o, n in zip(objs, norm):
            if n["mode"] == 2:          # 칸 이름(굵은 글씨)은 그대로
                continue
            cy = (n["y0"] + n["y1"]) / 2
            if cy > top or any(_inside(n, b) for b in keep):
                continue
            hide.append(o)
    return hide


def render_masked(page, scale: float, kind: str):
    """값 글자를 쪽에서 빼고(배경 무늬·선은 그대로) 그림으로 → PIL 그림."""
    if kind:
        hide = mask_boxes(page, page.get_textpage(), kind)
        for o in hide:
            page.remove_obj(o["obj"])
        if hide:
            page.gen_content()
    return page.render(scale=scale).to_pil()
