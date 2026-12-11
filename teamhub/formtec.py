"""폼텍 디자인프로 9 라벨(.dgz) — 지난 라벨을 양식으로 새 값(Lot·제조일·유통기한·내용량·수입원)만 바꿔 새 라벨 만들기.

.dgz = zip 안에 Design/<이름>.dgf 하나 (zip 안 이름은 CP949).
.dgf = 머리 + [int32 칸번호][int32 크기][내용] 반복 + 00 01 00 00 + 꼬리 '65,N/ ' (N = 꼬리 위치 - 69).
글자 객체 = 11 27 00 00 + int32 글자 수 + UTF-16LE 글자. (사무실 PC 에서 디자인프로로 열어 확인한 make_label.py 방식 그대로)
"""
import io
import re
import struct
import zipfile

MARK = b"\x11\x27\x00\x00"
TRAILER = re.compile(rb"(\d+),(\d+)/ ")

# 칸 이름 → 바꿀 값 종류. (제조원·제조국 같은 건 안 걸리게 '일'·'번호' 까지 봄)
KEYS = [
    ("mfg", r"제\s*조\s*일\s*자?|제조년월일|제조\s*연월일|MFG\.?\s*DATE|MFD\.?|DATE\s*OF\s*MANUFACTUR\w*|MANUFACTUR\w*\s*DATE|PRODUCTION\s*DATE"),
    ("exp", r"유\s*통\s*기\s*한|사\s*용\s*기\s*한|소\s*비\s*기\s*한|품질\s*유지\s*기한|EXP\w*\.?\s*DATE|EXP\.?|EXPIRY|BEST\s*BEFORE|SHELF\s*LIFE"),
    ("lot", r"LOT\s*NO\.?|LOT|BATCH\s*NO\.?|BATCH|BAT\.?\s*NO\.?|제\s*조\s*번\s*호|로\s*트\s*번\s*호"),
    ("net", r"내\s*용\s*량|NET\s*WEIGHT|NET\s*WT\.?|NET|순\s*중\s*량|중\s*량"),
]
# 줄 맨 앞 칸: 값은 두 칸 이상 띄운 곳까지 (그 뒤 'NET: 25kg' 같은 다음 칸은 따로)
_KEY_RE = [(k, re.compile(rf"^(\s*(?:{p})(?![A-Za-z가-힣])\s*[:：]?\s*)(.*?)(\s{{2,}}\S.*)?\s*$", re.I)) for k, p in KEYS]
_IMPORTER = re.compile(r"^(\s*)(수입원\s*\(\s*판매원\s*\)|판매원|수입원)(\s*[:：]\s*)(.*이알씨.*)$")
_DATE = re.compile(r"(\d{4})\s*([./\-년])\s*(\d{1,2})\s*([./\-월])\s*(\d{1,2})\s*(일?)")


class LabelError(Exception):
    pass


def read_dgz(data: bytes) -> tuple:
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        infos = z.infolist()
        if len(infos) != 1:
            raise LabelError("폼텍 라벨 파일 모양이 아닙니다 (안에 파일이 하나가 아님)")
        return infos[0], z.read(infos[0])


def _find_blocks(data: bytes) -> tuple:
    m = TRAILER.search(data[-400:])
    if not m:
        raise LabelError("라벨 파일 끝부분을 못 찾았습니다")
    tr = len(data) - min(400, len(data)) + m.start()
    for start in range(0x100, 0x800):
        o = start
        while o + 8 <= tr:
            cell, size = struct.unpack_from("<ii", data, o)
            if not (0 < cell < 1000 and 0 < size <= tr - o - 8):
                break
            o += 8 + size
            if o == tr - 4:
                return start, o
    raise LabelError("라벨 칸을 못 찾았습니다")


def _texts(block: bytes):
    """블록 안 글자 객체들: (시작, 끝, 글자). 그림 등 글자가 아닌 건 건너뜀."""
    i = 0
    while True:
        j = block.find(MARK, i)
        if j < 0:
            return
        n = int.from_bytes(block[j + 4:j + 8], "little")
        end = j + 8 + n * 2
        text = None
        if 0 < n < 5000 and end <= len(block):
            try:
                text = block[j + 8:end].decode("utf-16-le")
            except UnicodeDecodeError:
                text = None
        if text is None or "\x00" in text:
            i = j + 4
            continue
        yield j, end, text
        i = end


def _fmt_date(new: str, old: str) -> str:
    """새 날짜(YYYY-MM-DD)를 지난 라벨에 적힌 모양(2024.12.19 / 2024-12-19 / 2024년 12월 19일)대로."""
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", new or "")
    if not m:
        return new
    y, mo, d = m[1], int(m[2]), int(m[3])
    o = _DATE.search(old or "")
    if o and o[2] == "년":
        return f"{y}년 {mo:02d}월 {d:02d}일" if len(o[3]) == 2 else f"{y}년 {mo}월 {d}일"
    sep = o[2] if o else "."
    return f"{y}{sep}{mo:02d}{sep}{d:02d}"


def _value(kind: str, new: dict, old: str) -> str:
    v = str(new.get(kind) or "").strip()
    return _fmt_date(v, old) if kind in ("mfg", "exp") else v


def _looks_value(kind: str, s: str) -> bool:
    s = s.strip()
    if not s or len(s) > 40:
        return False
    if kind in ("mfg", "exp"):
        return bool(_DATE.search(s) or re.fullmatch(r"\d{6,8}", s))
    if kind == "net":
        return bool(re.search(r"\d", s) and re.search(r"kg|g|l|ml|㎏|ℓ", s, re.I))
    return bool(re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z\-_/.() ]*", s))


_IMPORTER_KEY = re.compile(r"^(\s*)(수입원\s*\(\s*판매원\s*\)|판매원|수입원)(\s*[:：]\s*)$")
# 줄 가운데 칸: 'Origin: Elixarome       Batch: 20260825-01/S48385' (값은 두 칸 이상 띄운 곳이나 줄 끝까지)
_INLINE = [(k, re.compile(rf"(?<![A-Za-z가-힣])((?:{p})(?![A-Za-z가-힣])\s*[:：]\s*)(\S(?:.*?\S)?)(?=\s{{2,}}|$)", re.I)) for k, p in KEYS]


def _set(report: dict, kind: str, old: str, v: str):
    report.setdefault(kind, set()).add(f"{old.strip()} → {v}" if v != old.strip() else f"{v} (그대로)")


def _importer_want(new: dict) -> str:
    return {"erc": "수입원(판매원)", "other": "판매원"}.get(new.get("importer") or "", "")


def _patch_lines(lines: list, new: dict, report: dict) -> dict:
    """한 글자 객체의 줄들을 바꿈. 값이 없는 칸 이름 줄({줄 번호: 종류})을 돌려줌 — 값은 다음 객체의 같은 줄에 있음."""
    keys_only = {}
    for li, line in enumerate(lines):
        hit = False
        for kind, rx in _KEY_RE:                     # 줄 맨 앞 칸 이름
            m = rx.match(line)
            if not m:
                continue
            hit = True
            if not m[2] and not m[3]:
                keys_only[li] = kind
                break
            v = _value(kind, new, m[2]) if m[2] else ""
            if v:
                _set(report, kind, m[2], v)
            elif m[2]:
                report.setdefault("keep_" + kind, set()).add(m[2])
            lines[li] = m[1] + (v or m[2]) + _inline(m[3] or "", new, report)
            break
        if hit:
            continue
        imp = _IMPORTER.match(line)                  # '판매원 : 주식회사 이알씨' (한 줄에 같이)
        want = _importer_want(new)
        if imp and want:
            if imp[2].replace(" ", "") != want:
                report.setdefault("importer", set()).add(f"{imp[2]} → {want}")
            lines[li] = imp[1] + want + imp[3] + imp[4]
            continue
        if _IMPORTER_KEY.match(line):
            keys_only[li] = "importer"
            continue
        lines[li] = _inline(line, new, report)       # 줄 가운데 칸
    return keys_only


def _inline(line: str, new: dict, report: dict) -> str:
    for kind, rx in _INLINE:
        def rep(m, kind=kind):
            v = _value(kind, new, m[2])
            if not v:
                report.setdefault("keep_" + kind, set()).add(m[2])
                return m[0]
            _set(report, kind, m[2], v)
            return m[1] + v
        line = rx.sub(rep, line)
    return line


def _patch_block(block: bytes, new: dict, report: dict) -> bytes:
    objs = list(_texts(block))
    texts = [t for _, _, t in objs]
    for k in range(len(texts)):
        lines = texts[k].split("\r\n")
        keys_only = _patch_lines(lines, new, report)
        texts[k] = "\r\n".join(lines)
        if not keys_only or k + 1 >= len(texts):
            continue
        # 칸 이름 객체 다음 객체가 값: 같은 줄 번호끼리 짝 (한글라벨 표). 칸 이름이 한 줄뿐이면 값 객체 첫 줄
        vals = texts[k + 1].split("\r\n")
        single = len(lines) == 1
        for li, kind in keys_only.items():
            vi = 0 if single else li
            if vi >= len(vals):
                continue
            old = vals[vi]
            if kind == "importer":
                want = _importer_want(new)
                if want and "이알씨" in old:     # 회사가 이알씨인 라벨만 칸 이름을 바꿈 (켐코스 라벨은 주소·경고표지까지 달라서 안 건드림)
                    cur = re.sub(r"\s", "", lines[li]).rstrip(":：")
                    if cur != want:
                        report.setdefault("importer", set()).add(f"{cur} → {want}")
                    lines[li] = re.sub(r"(수입원\s*\(\s*판매원\s*\)|판매원|수입원)", want, lines[li], count=1)
                elif want:
                    report.setdefault("warn", set()).add(f"양식 라벨의 판매원이 '{old.strip()}' — 이알씨 라벨이 아니라 수입원·주소·경고표지를 직접 확인해 주세요")
                continue
            if not _looks_value(kind, old):
                continue
            v = _value(kind, new, old)
            if v:
                _set(report, kind, old, v)
                vals[vi] = v
            else:
                report.setdefault("keep_" + kind, set()).add(old.strip())
        texts[k] = "\r\n".join(lines)
        texts[k + 1] = "\r\n".join(vals)
    out, i = bytearray(), 0
    for (j, end, old), t in zip(objs, texts):
        if t == old:
            continue
        out += block[i:j + 4] + len(t).to_bytes(4, "little") + t.encode("utf-16-le")
        i = end
    out += block[i:]
    return bytes(out)


def _fix_trailer(out: bytearray) -> bytes:
    m = TRAILER.search(bytes(out[-400:]))
    if not m:
        raise LabelError("라벨 파일 끝부분을 못 찾았습니다")
    pos = len(out) - min(400, len(out)) + m.start()
    old_tr = m.group(0)
    new_tr = m.group(1) + b"," + str(pos - 69).encode() + b"/ "
    pad = len(old_tr) - len(new_tr)
    out[pos:pos + len(old_tr)] = new_tr + b" " * pad if pad >= 0 else new_tr
    if pad < 0:                    # 새 꼬리가 길어지면 뒤 공백을 그만큼 지워 파일 끝 길이를 맞춤 (make_label.py 와 같이)
        del out[pos + len(new_tr):pos + len(new_tr) - pad]
    return bytes(out)


def patch_dgf(data: bytes, new: dict) -> tuple:
    start, end = _find_blocks(data)
    out, o, report = bytearray(data[:start]), start, {}
    while o < end:
        cell, size = struct.unpack_from("<ii", data, o)
        block = _patch_block(data[o + 8:o + 8 + size], new, report)
        out += struct.pack("<ii", cell, len(block)) + block
        o += 8 + size
    out += data[end:]
    return _fix_trailer(out), report


def label_texts(dgz: bytes) -> list:
    """라벨 안 글자들 (확인용) — 칸이 반복되니 중복은 한 번만."""
    _, data = read_dgz(dgz)
    start, end = _find_blocks(data)
    seen, o = [], start
    while o < end:
        cell, size = struct.unpack_from("<ii", data, o)
        for _, _, t in _texts(data[o + 8:o + 8 + size]):
            if t not in seen:
                seen.append(t)
        o += 8 + size
    return seen


def make_label(template: bytes, out_stem: str, new: dict) -> tuple:
    """지난 라벨(template .dgz) → 새 라벨 .dgz 바이트, 바꾼 내용 보고.
    new = {lot, mfg (YYYY-MM-DD), exp, net, importer: 'erc' | 'other' | ''}"""
    _, data = read_dgz(template)
    body, report = patch_dgf(data, new)
    # 디자인프로는 zip 안 이름을 UTF-8 표시 없이 CP949 로 씀 → 같은 길이 ASCII 이름으로 쓰고 바이트를 바꿔 넣음
    name = ("Design/" + out_stem + ".dgf").encode("cp949", "replace")
    placeholder = b"D" * len(name)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(placeholder.decode(), body)
    raw = buf.getvalue()
    if raw.count(placeholder) != 2:
        raise LabelError("라벨 파일 이름을 넣지 못했습니다")
    rep = {k: sorted(v) for k, v in report.items()}
    missing = [k for k in ("mfg", "net") if str(new.get(k) or "").strip() and k not in rep]   # 한글라벨엔 Lot 칸이 없음
    return raw.replace(placeholder, name), rep, missing
