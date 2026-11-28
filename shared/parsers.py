"""문서 파서 - .txt/.csv/.md/.pdf/.hwp/.hwpx 에서 텍스트를 추출한다.

배치(임베딩)와 서버(원문 보기)가 함께 사용한다. 모든 파서는 순수 Python 라이브러리만 쓰므로
내부망에 오프라인으로 설치할 수 있다.

- 텍스트 계열: 인코딩 폴백(utf-8-sig → cp949)
- PDF: pypdf (텍스트 PDF만. 스캔본은 안내 후 건너뜀)
- HWPX: zip + XML (표는 행 단위 "셀 | 셀" 텍스트)
- HWP 5.0: olefile + zlib 레코드 파싱 (본문 문단 텍스트, 표는 줄 단위로 평탄화)
- DRM/암호/배포용 문서: UnsupportedDocumentError("복호화 후 다시 배치" 안내)
"""

import logging
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from shared.config import UNSUPPORTED_FORMAT_MESSAGE

logger = logging.getLogger(__name__)

ENCODINGS = ("utf-8-sig", "cp949")
SCANNED_PDF_MIN_CHARS_PER_PAGE = 20


class UnsupportedDocumentError(Exception):
    """처리할 수 없는 문서 (DRM, 암호, 스캔본 등). 메시지는 사용자 안내 문구다."""


@dataclass
class Segment:
    text: str
    page: int | None = None
    # 기록 단위 세그먼트(CSV 행 등)이면 메타데이터 dict, 일반 텍스트면 None (shared/records.py)
    meta: dict | None = None
    prefix_len: int = 0


# ── 텍스트 계열 ───────────────────────────────────────────


def _read_text(file_path: str, newline: str | None = None) -> str:
    """UTF-8(BOM 포함) → CP949 순으로 읽는다. newline=""은 CSV용(줄바꿈 원형 유지), 기본은 줄바꿈을 \\n으로 통일."""
    last_error = None
    for enc in ENCODINGS:
        try:
            with open(file_path, encoding=enc, newline=newline) as f:
                return f.read()
        except UnicodeDecodeError as e:
            last_error = e
    raise UnsupportedDocumentError(
        f"문자 인코딩을 인식할 수 없습니다(UTF-8/CP949 아님). {UNSUPPORTED_FORMAT_MESSAGE} ({last_error})"
    )


def _parse_text(file_path: str) -> list[Segment]:
    text = _read_text(file_path)
    return [Segment(text)] if text.strip() else []


def _parse_csv(file_path: str) -> list[Segment]:
    """CSV: 1행 = 기록 1건. 행마다 "헤더: 값" 줄로 만들어 각 청크에 헤더 정보가 포함된다 (BR-04).

    날짜/문의자/분류 열은 헤더 이름으로 자동 인식해 메타데이터로 저장한다 (shared/records.py).
    """
    from shared.records import csv_records

    return [Segment(r.text, meta=r.meta, prefix_len=r.prefix_len) for r in csv_records(_read_text(file_path, newline=""))]


# ── PDF ───────────────────────────────────────────────────


def _parse_pdf(file_path: str) -> list[Segment]:
    from pypdf import PdfReader

    try:
        reader = PdfReader(file_path)
    except Exception as e:
        raise UnsupportedDocumentError(f"PDF를 열 수 없습니다. {UNSUPPORTED_FORMAT_MESSAGE} ({e})")
    if reader.is_encrypted:
        try:
            if not reader.decrypt(""):
                raise ValueError("password required")
        except Exception:
            raise UnsupportedDocumentError(f"암호화된 PDF입니다. {UNSUPPORTED_FORMAT_MESSAGE}")

    segments = []
    for i, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception as e:
            logger.warning(f"PDF 페이지 추출 실패 ({file_path} p.{i}): {e}")
            text = ""
        if text.strip():
            segments.append(Segment(text, page=i))

    total_chars = sum(len(s.text.strip()) for s in segments)
    if not reader.pages or total_chars < SCANNED_PDF_MIN_CHARS_PER_PAGE * len(reader.pages):
        raise UnsupportedDocumentError(
            "텍스트가 없는 PDF(스캔 이미지)입니다. OCR은 지원하지 않으므로 텍스트 PDF나 .txt로 변환하여 다시 배치해주세요."
        )
    return segments


# ── HWPX ──────────────────────────────────────────────────


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _hwpx_paragraph_text(p) -> str:
    parts = []
    for el in p.iter():
        name = _local(el.tag)
        if name == "t":
            if el.text:
                parts.append(el.text)
            for child in el:  # 탭/줄바꿈 등 인라인 요소 뒤 텍스트
                if child.tail:
                    parts.append(child.tail)
        elif name in ("lineBreak",):
            parts.append("\n")
    return "".join(parts)


def _hwpx_walk(el, out: list[str]):
    """문단은 한 줄씩, 표는 행 단위 "셀 | 셀"로 출력한다. 표 안의 문단은 중복 출력하지 않는다."""
    name = _local(el.tag)
    if name == "tbl":
        for tr in (c for c in el.iter() if _local(c.tag) == "tr"):
            cells = []
            for tc in (c for c in tr if _local(c.tag) == "tc"):
                cell_text = " ".join(
                    _hwpx_paragraph_text(p).strip() for p in tc.iter() if _local(p.tag) == "p"
                ).strip()
                cells.append(cell_text)
            if any(cells):
                out.append(" | ".join(cells))
        return
    if name == "p":
        # 문단 안에 표가 있으면 표를 먼저 처리하고, 표 밖 텍스트만 출력
        tables = [c for c in el.iter() if _local(c.tag) == "tbl" and c is not el]
        if tables:
            for tbl in tables:
                _hwpx_walk(tbl, out)
            return
        text = _hwpx_paragraph_text(el).strip()
        if text:
            out.append(text)
        return
    for child in el:
        _hwpx_walk(child, out)


def _parse_hwpx(file_path: str) -> list[Segment]:
    try:
        zf = zipfile.ZipFile(file_path)
    except zipfile.BadZipFile:
        raise UnsupportedDocumentError(f"HWPX 파일을 열 수 없습니다(DRM 또는 손상). {UNSUPPORTED_FORMAT_MESSAGE}")
    with zf:
        names = zf.namelist()
        manifest = next((n for n in names if n.lower() == "meta-inf/manifest.xml"), None)
        if manifest and b"encryption" in zf.read(manifest).lower():
            raise UnsupportedDocumentError(f"암호화된 HWPX 문서입니다. {UNSUPPORTED_FORMAT_MESSAGE}")
        sections = sorted(
            (n for n in names if n.lower().startswith("contents/section") and n.lower().endswith(".xml")),
            key=lambda n: int("".join(ch for ch in Path(n).stem if ch.isdigit()) or 0),
        )
        if not sections:
            raise UnsupportedDocumentError(f"HWPX 본문을 찾을 수 없습니다. {UNSUPPORTED_FORMAT_MESSAGE}")
        out: list[str] = []
        for name in sections:
            root = ElementTree.fromstring(zf.read(name))
            _hwpx_walk(root, out)
    text = "\n".join(out)
    return [Segment(text)] if text.strip() else []


# ── HWP 5.0 ───────────────────────────────────────────────

_HWPTAG_PARA_TEXT = 67
# 8 WCHAR(16바이트)를 차지하는 인라인/확장 컨트롤 문자
_HWP_WIDE_CONTROLS = {1, 2, 3, 4, 5, 6, 7, 8, 9, 11, 12, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23}


def _hwp_para_text(data: bytes) -> str:
    chars = []
    count = len(data) // 2
    i = 0
    while i < count:
        code = struct.unpack_from("<H", data, i * 2)[0]
        if code < 32:
            if code in _HWP_WIDE_CONTROLS:
                i += 8
                continue
            if code in (10, 13):
                chars.append("\n")
            elif code in (24, 25, 26, 27, 28, 29, 30, 31):
                chars.append(" ")
            i += 1
            continue
        chars.append(chr(code))
        i += 1
    return "".join(chars)


def _hwp_records_text(data: bytes) -> list[str]:
    texts = []
    pos, size_total = 0, len(data)
    while pos + 4 <= size_total:
        header = struct.unpack_from("<I", data, pos)[0]
        pos += 4
        tag = header & 0x3FF
        size = (header >> 20) & 0xFFF
        if size == 0xFFF:
            if pos + 4 > size_total:
                break
            size = struct.unpack_from("<I", data, pos)[0]
            pos += 4
        payload = data[pos:pos + size]
        pos += size
        if tag == _HWPTAG_PARA_TEXT:
            text = _hwp_para_text(payload).strip()
            if text:
                texts.append(text)
    return texts


def _parse_hwp(file_path: str) -> list[Segment]:
    import olefile

    if not olefile.isOleFile(file_path):
        raise UnsupportedDocumentError(f"HWP 5.0 형식이 아니거나 DRM이 적용된 파일입니다. {UNSUPPORTED_FORMAT_MESSAGE}")
    ole = olefile.OleFileIO(file_path)
    try:
        if not ole.exists("FileHeader"):
            raise UnsupportedDocumentError(f"HWP 헤더를 찾을 수 없습니다. {UNSUPPORTED_FORMAT_MESSAGE}")
        header = ole.openstream("FileHeader").read()
        if not header.startswith(b"HWP Document File"):
            raise UnsupportedDocumentError(f"HWP 5.0 문서가 아닙니다. {UNSUPPORTED_FORMAT_MESSAGE}")
        flags = struct.unpack_from("<I", header, 36)[0]
        compressed = bool(flags & 0x01)
        if flags & 0x02:
            raise UnsupportedDocumentError(f"암호가 설정된 HWP 문서입니다. {UNSUPPORTED_FORMAT_MESSAGE}")
        if flags & 0x04:
            raise UnsupportedDocumentError(f"배포용 HWP 문서는 본문이 암호화되어 있습니다. {UNSUPPORTED_FORMAT_MESSAGE}")
        if flags & 0x10:
            raise UnsupportedDocumentError(f"DRM 보안 HWP 문서입니다. {UNSUPPORTED_FORMAT_MESSAGE}")

        sections = sorted(
            (entry for entry in ole.listdir() if len(entry) == 2 and entry[0] == "BodyText" and entry[1].startswith("Section")),
            key=lambda e: int(e[1][len("Section"):] or 0),
        )
        texts = []
        for entry in sections:
            data = ole.openstream(entry).read()
            if compressed:
                data = zlib.decompress(data, -15)
            texts.extend(_hwp_records_text(data))
    finally:
        ole.close()
    text = "\n".join(texts)
    return [Segment(text)] if text.strip() else []


# ── 진입점 ────────────────────────────────────────────────

PARSERS = {
    ".txt": _parse_text,
    ".md": _parse_text,
    ".csv": _parse_csv,
    ".pdf": _parse_pdf,
    ".hwpx": _parse_hwpx,
    ".hwp": _parse_hwp,
}


def parse_file(file_path: str) -> list[Segment]:
    """파일을 텍스트 세그먼트 목록으로 변환한다.

    Raises: UnsupportedDocumentError - 지원하지 않거나 읽을 수 없는 문서 (메시지는 안내 문구)
    """
    ext = Path(file_path).suffix.lower()
    parser = PARSERS.get(ext)
    if parser is None:
        raise UnsupportedDocumentError(UNSUPPORTED_FORMAT_MESSAGE)
    return parser(file_path)


def extract_full_text(file_path: str) -> str:
    """원문 보기용 전체 텍스트. PDF는 페이지 구분 표시를 넣는다."""
    parts = []
    for seg in parse_file(file_path):
        if seg.page is not None:
            parts.append(f"──── p.{seg.page} ────\n{seg.text}")
        else:
            parts.append(seg.text)
    return "\n\n".join(parts)
