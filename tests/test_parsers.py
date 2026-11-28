"""shared/parsers.py 및 청킹 테스트."""

import struct
import zipfile
import zlib

import pytest

from batch.embedding import chunk_segments, scan_directory
from shared.parsers import Segment, UnsupportedDocumentError, _hwp_records_text, parse_file


def test_txt_cp949_and_bom(tmp_path):
    p = tmp_path / "cp949.txt"
    p.write_bytes("사내 규정 안내".encode("cp949"))
    assert parse_file(str(p))[0].text == "사내 규정 안내"

    c = tmp_path / "bom.csv"
    c.write_bytes("이름,값\n항목1,100\n".encode("utf-8-sig"))
    text = parse_file(str(c))[0].text
    assert text.startswith("이름: 항목1")


def test_markdown_parsed_without_unstructured(tmp_path):
    p = tmp_path / "a.md"
    p.write_text("# 제목\n\n본문", encoding="utf-8")
    assert "# 제목" in parse_file(str(p))[0].text


def test_unsupported_extension(tmp_path):
    p = tmp_path / "a.docx"
    p.write_bytes(b"x")
    with pytest.raises(UnsupportedDocumentError):
        parse_file(str(p))


def _hwpx(path, section_xml: str, manifest: str | None = None):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("mimetype", "application/hwp+zip")
        zf.writestr("Contents/section0.xml", section_xml)
        if manifest:
            zf.writestr("META-INF/manifest.xml", manifest)


def test_hwpx_paragraphs_and_tables(tmp_path):
    ns = 'xmlns:hp="http://www.hancom.co.kr/hwpml/2011/paragraph" xmlns:hs="http://www.hancom.co.kr/hwpml/2011/section"'
    xml = (
        f"<hs:sec {ns}>"
        "<hp:p><hp:run><hp:t>첫 문단</hp:t></hp:run></hp:p>"
        "<hp:p><hp:run><hp:tbl><hp:tr>"
        "<hp:tc><hp:subList><hp:p><hp:run><hp:t>구분</hp:t></hp:run></hp:p></hp:subList></hp:tc>"
        "<hp:tc><hp:subList><hp:p><hp:run><hp:t>일수</hp:t></hp:run></hp:p></hp:subList></hp:tc>"
        "</hp:tr></hp:tbl></hp:run></hp:p>"
        "</hs:sec>"
    )
    p = tmp_path / "a.hwpx"
    _hwpx(p, xml)
    text = parse_file(str(p))[0].text
    assert text.splitlines() == ["첫 문단", "구분 | 일수"]


def test_hwpx_encrypted_or_broken(tmp_path):
    p = tmp_path / "drm.hwpx"
    p.write_bytes(b"DRM-ENCRYPTED-BLOB")
    with pytest.raises(UnsupportedDocumentError):
        parse_file(str(p))
    e = tmp_path / "enc.hwpx"
    _hwpx(e, "<sec/>", manifest="<manifest><encryption-data/></manifest>")
    with pytest.raises(UnsupportedDocumentError):
        parse_file(str(e))


def test_hwp_not_ole(tmp_path):
    p = tmp_path / "a.hwp"
    p.write_bytes(b"not an ole file")
    with pytest.raises(UnsupportedDocumentError):
        parse_file(str(p))


def test_hwp_record_parsing():
    def record(tag, payload):
        return struct.pack("<I", tag | (len(payload) << 20)) + payload

    # 확장 컨트롤(코드 11, 8 WCHAR) + 일반 문자 + 문단 끝(13)
    ctrl = struct.pack("<H", 11) + b"\x00" * 14
    para = ctrl + "휴가 규정".encode("utf-16-le") + struct.pack("<H", 13)
    data = record(66, b"\x00" * 4) + record(67, para) + record(67, "둘째".encode("utf-16-le"))
    assert _hwp_records_text(data) == ["휴가 규정", "둘째"]
    assert zlib.decompress(zlib.compress(data)[2:-4], -15) == data  # raw deflate 경로 확인


def test_pdf_text_and_scanned(tmp_path):
    from pypdf import PdfWriter

    blank = tmp_path / "scan.pdf"
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    with open(blank, "wb") as f:
        w.write(f)
    with pytest.raises(UnsupportedDocumentError):
        parse_file(str(blank))


def test_chunk_segments_tracks_pages():
    segs = [Segment("가" * 1400, page=1), Segment("나" * 1400, page=2), Segment("다" * 1400, page=3)]
    chunks = chunk_segments(segs, ".pdf")
    assert chunks[0].page == 1
    assert chunks[-1].page == 3
    assert all(len(c.text) <= 1500 for c in chunks)


def test_scan_directory_classifies(tmp_path):
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    (tmp_path / "b.hwp").write_bytes(b"x")
    (tmp_path / "c.xlsx").write_bytes(b"x")
    (tmp_path / "~$a.txt").write_text("x", encoding="utf-8")
    (tmp_path / ".hidden.txt").write_text("x", encoding="utf-8")
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "d.pdf").write_bytes(b"x")
    supported, unsupported = scan_directory(str(tmp_path))
    assert set(supported) == {"a.txt", "b.hwp", "sub/d.pdf"}
    assert unsupported == ["c.xlsx"]


def test_retry_delay_caps_and_gives_up_on_long_waits():
    from batch.embedding import MAX_RETRY_WAIT, _retry_delay

    class Resp:
        def __init__(self, headers):
            self.headers = headers

    class Err(Exception):
        def __init__(self, msg, headers=None):
            super().__init__(msg)
            self.response = Resp(headers or {})

    assert _retry_delay(Err("x", {"retry-after": "30"}), 0) == 30
    assert _retry_delay(Err("x", {"retry-after": "200"}), 0) == MAX_RETRY_WAIT
    assert _retry_delay(Err("quota exceeded", {"retry-after": "69984"}), 0) is None  # 일일 할당량 소진
    assert _retry_delay(Err("{'retryDelay': '33s'}"), 0) == 35
    assert _retry_delay(Err("{'retryDelay': '69984s'}"), 0) is None
    assert 2 <= _retry_delay(Err("server busy"), 0) <= 3
