"""문의·조치 기록 단위 분할 (shared/records.py) + 청킹/배치/검색 연동 테스트."""

from unittest.mock import MagicMock, patch

from shared.records import csv_records, query_filters, split_text_records

USER_SAMPLE = """12/29
ㅇㅇ지점 ㅇㅇㅇ계장
OTP 오류로 인터넷뱅킹 로그인이 안 된다는 문의
영업점 방문하여 OTP 재발급 안내

00지점 000과장
외화송금 한도 문의
연간 5만불 초과 시 증빙 필요 안내

12/30
강남지점 김민수 대리
카드 분실 신고 방법 문의
분실 등록 후 재발급 신청 안내
"""


def test_user_format_date_header_applies_to_following_records():
    records = split_text_records(USER_SAMPLE)
    assert len(records) == 3
    assert records[0].meta == {"date": "12-29", "month": 12, "branch": "ㅇㅇ지점", "requester": "ㅇㅇ지점 ㅇㅇㅇ계장"}
    # 날짜 줄이 없는 두 번째 기록은 위의 날짜를 물려받고, 텍스트 앞에 날짜 문맥을 붙인다
    second = records[1]
    assert second.meta["date"] == "12-29" and second.meta["branch"] == "00지점"
    assert second.text.startswith("[12-29]\n") and second.text[second.prefix_len:].startswith("00지점 000과장")
    assert records[2].meta["date"] == "12-30" and records[2].meta["requester"] == "강남지점 김민수 대리"


def test_records_without_blank_lines_are_split():
    inline = "12월 29일(월)\n강남지점 김민수 대리\n문의: 카드 분실\n조치: 재발급 안내\n역삼지점 이서연 계장\n문의: OTP 잠김\n조치: 방문 안내\n"
    records = split_text_records(inline)
    assert [r.meta["branch"] for r in records] == ["강남지점", "역삼지점"]
    assert all(r.meta["date"] == "12-29" for r in records)

    oneliners = "12/29 강남지점 카드 분실 문의 - 재발급 안내\n12/29 역삼지점 OTP 오류 문의 - 재발급\n12/30 수원지점 송금 한도 문의 - 증빙 필요"
    records = split_text_records(oneliners)
    assert [(r.meta["date"], r.meta["branch"]) for r in records] == [
        ("12-29", "강남지점"), ("12-29", "역삼지점"), ("12-30", "수원지점")]


def test_markdown_records_and_plain_question_answer_blocks():
    md = "## 2024.12.29\n### 강남지점 김민수 대리\n- 문의: 카드 분실\n- 조치: 재발급\n\n### 역삼지점 이서연 계장\n- 문의: OTP\n- 조치: 방문 안내\n"
    records = split_text_records(md)
    assert [r.meta["date"] for r in records] == ["2024-12-29", "2024-12-29"]
    assert records[1].meta["requester"] == "역삼지점 이서연 계장"

    # 날짜/문의자 없이 "문의 줄 + 조치 줄" 묶음만 반복돼도 기록 문서로 본다
    plain = "비밀번호 분실 문의\n본인 인증 후 재설정 안내\n\nATM 미출금 문의\n익일 입금 처리\n\n통장 재발행 수수료 문의\n2000원 안내\n"
    assert len(split_text_records(plain)) == 3


def test_regular_documents_are_not_treated_as_records():
    manual = ("# 여신 업무 매뉴얼\n\n## 1. 목적\n" + "이 매뉴얼은 여신 업무의 표준 절차를 정의한다. " * 12
              + "\n\n## 2. 적용 범위\n" + "본 매뉴얼은 전 영업점의 여신 업무에 적용한다. " * 12)
    assert split_text_records(manual) is None
    assert split_text_records("한 문단짜리 문서입니다.") is None


def test_csv_rows_become_records_with_roles_detected_by_header():
    raw = ("날짜,문의자,문의 대분류,중분류,문의내용,조치방법\n"
           "2024-12-29,강남지점 김민수 대리,카드,분실,카드를 잃어버림,재발급 안내\n"
           "12/30,역삼지점 이서연,전자금융,OTP,OTP 잠김,영업점 방문 안내\n"
           ",,,,,\n")
    records = csv_records(raw)
    assert len(records) == 2  # 빈 행 제외
    assert records[0].meta == {"date": "2024-12-29", "month": 12, "requester": "강남지점 김민수 대리",
                               "branch": "강남지점", "category": "카드 > 분실"}
    assert records[0].text.splitlines()[-1] == "조치방법: 재발급 안내"
    assert records[1].meta["date"] == "12-30" and records[1].meta["category"] == "전자금융 > OTP"


def test_query_filters_and_matching():
    assert query_filters("12/29 강남지점 카드 분실 어떻게 처리했어?") == {"date": "12-29", "month": 12, "branch": "강남지점"}
    assert query_filters("12월에 역삼지점 OTP 문의") == {"month": 12, "branch": "역삼지점"}
    assert query_filters("2024년 12월 30일 문의") == {"date": "12-30", "month": 12}
    assert query_filters("OTP 잠김 해결 방법") == {}


def test_chunk_segments_uses_record_units(tmp_path):
    from batch.embedding import chunk_segments
    from shared.parsers import parse_file

    txt = tmp_path / "문의.txt"
    txt.write_text(USER_SAMPLE, encoding="utf-8")
    chunks = chunk_segments(parse_file(str(txt)), ".txt")
    assert len(chunks) == 3 and all(c.meta for c in chunks)

    csv_file = tmp_path / "문의.csv"
    csv_file.write_text("날짜,문의내용,조치방법\n12/29,OTP 잠김,방문 안내\n12/30,카드 분실,재발급\n", encoding="cp949")
    chunks = chunk_segments(parse_file(str(csv_file)), ".csv")
    assert [c.meta["date"] for c in chunks] == ["12-29", "12-30"]


def _sqlite(path):
    from shared.db import SQLiteRepository

    return SQLiteRepository(path)


def test_batch_embeds_only_new_records_when_file_grows(tmp_path):
    """매일 덧붙는 기록 파일: 두 번째 실행에서는 새 기록만 임베딩하고 기존 기록은 재사용한다."""
    docs = tmp_path / "docs"
    docs.mkdir()
    log = docs / "문의기록.txt"
    log.write_text(USER_SAMPLE, encoding="utf-8")
    sqlite_path = str(tmp_path / "meta.db")

    store: dict[str, dict] = {}
    chroma = MagicMock()
    chroma.count.side_effect = lambda: len(store)
    chroma.ids_by_doc.side_effect = lambda doc_id: {k for k, v in store.items() if v["doc_id"] == doc_id}
    chroma.delete_ids.side_effect = lambda ids: [store.pop(i, None) for i in ids]
    chroma.upsert.side_effect = lambda doc_id, ids, texts, embs, metas: store.update(zip(ids, metas))
    embedded: list[list[str]] = []

    def fake_embed(texts):
        embedded.append(list(texts))
        return [[0.1, 0.2]] * len(texts)

    with patch("batch.batch.DOCUMENTS_DIR", str(docs)), \
         patch("batch.batch.ChromaRepository", return_value=chroma), \
         patch("batch.batch.SQLiteRepository", side_effect=lambda: _sqlite(sqlite_path)), \
         patch("batch.batch.embed_texts", side_effect=fake_embed), \
         patch("batch.batch.count_over_limit", return_value=0), \
         patch("batch.batch.model_signature", return_value="sig"), \
         patch("batch.batch.extract_entities") as extract:
        from batch.batch import run

        assert run(full=False) == 0
        assert len(embedded[-1]) == 3
        first_meta = next(v for v in store.values() if v.get("branch") == "ㅇㅇ지점")
        assert first_meta["record"] == 1 and first_meta["md"] == "12-29"

        log.write_text(USER_SAMPLE + "\n12/31\n수원지점 박지훈 주임\n통장 재발행 문의\n수수료 2000원 안내\n", encoding="utf-8")
        assert run(full=False) == 0
        assert len(embedded[-1]) == 1 and "수원지점" in embedded[-1][0]
        assert len(store) == 4
        extract.assert_not_called()  # 기록 문서는 LLM 엔티티 추출을 하지 않는다

    repo = _sqlite(sqlite_path)
    assert len(repo.iter_chunk_tokens()) == 4  # 키워드 색인은 전체 기록 기준
    repo.close()


def _engine():
    with patch("backend.rag_engine.ChromaRepository") as chroma_cls, \
         patch("backend.rag_engine.GraphRepository") as graph_cls, \
         patch("backend.rag_engine.OpenAI"), patch("backend.rag_engine.AsyncOpenAI"):
        chroma_cls.return_value = MagicMock(count=MagicMock(return_value=0))
        graph_cls.return_value = MagicMock(search_related=MagicMock(return_value=[]))
        from backend.rag_engine import RAGEngine

        engine = RAGEngine()
    engine._keywords = MagicMock(search=MagicMock(return_value=[]))
    return engine


def _results(rows):
    return {"ids": [[r[0] for r in rows]], "documents": [[r[1] for r in rows]],
            "metadatas": [[r[2] for r in rows]], "distances": [[r[3] if len(r) > 3 else 0.2 for r in rows]]}


def test_merge_fills_context_with_many_short_records_and_labels_them():
    engine = _engine()
    rows = [(f"log.txt##r{i}", f"[12-29]\n강남지점 기록 {i} 문의와 조치", {
        "doc_id": "log.txt", "file_name": "log.txt", "record": 1, "prefix_len": 8,
        "date": "12-29", "branch": "강남지점"}) for i in range(12)]
    context, sources = engine._merge_results(_results(rows), [], [], None)
    assert context.count("[문서 1: log.txt · 기록 · 12-29 · 강남지점]") == 12  # 짧은 기록은 5건 제한 없이 예산 안에서 포함
    assert sources[0].hits == 12
    assert sources[0].excerpt.startswith("강남지점 기록")  # 날짜 접두어는 발췌에서 제외


def test_filtered_results_rank_matching_records_first():
    engine = _engine()
    general = _results([(f"d##r{i}", f"다른 지점 OTP 기록 {i}", {"doc_id": "d", "file_name": "d", "record": 1}, 0.1)
                        for i in range(40)])
    filtered = _results([("d##target", "강남지점 12/29 OTP 기록", {"doc_id": "d", "file_name": "d", "record": 1,
                                                               "branch": "강남지점"}, 0.7)])
    context, _ = engine._merge_results(general, [], [], None, filtered)
    first_record = context.split("\n\n")[0]
    assert "강남지점 12/29 OTP 기록" in first_record


def test_where_clause_from_filters():
    from backend.rag_engine import RAGEngine

    assert RAGEngine._where({"date": "12-29", "month": 12, "branch": "강남지점"}) == {
        "$and": [{"md": "12-29"}, {"branch": "강남지점"}]}
    assert RAGEngine._where({"month": 12}) == {"month": 12}
    assert RAGEngine._where({}) is None


def test_keyword_tokens_survive_morpheme_inconsistency():
    """형태소 분석이 질문/기록에서 다르게 잘라도(잠김→잠기다 / 문의→문+의) 음절 2-gram으로 맞고,
    질문 의도 표현(문의/처리/어떻게)은 질의 토큰에서 빠진다."""
    from shared.keyword_search import BM25Index, query_tokens, tokenize

    otp = "[12-29]\n강남지점 최유진대리\nOTP 비밀번호 오류 10회 초과로 인터넷뱅킹 잠김 문의\n영업점 방문하여 OTP 재발급 안내"
    atm = "[12-03]\n역삼지점 김민수계장\nATM에서 현금이 나오지 않았는데 출금 처리되었다는 문의\nATM 장애 확인 후 익일 입금 처리 예정 안내"
    assert "#잠김" in tokenize(otp)
    q = query_tokens("OTP 잠김 문의는 보통 어떻게 처리해?")
    assert "처리" not in q and "#문의" not in q and "#잠김" in q
    index = BM25Index().build([("otp", "d", " ".join(tokenize(otp))), ("atm", "d", " ".join(tokenize(atm)))])
    assert index.search(q, 2)[0][0] == "otp"
    assert query_tokens("문의 처리")  # 의도 표현뿐인 질문도 빈 질의가 되지 않는다


def test_batch_reprocesses_when_chunk_scheme_or_tokenizer_changes(tmp_path):
    """이전 버전 데이터(청킹/토큰 규칙 정보 없음) → 다음 증분 배치가 모든 문서를 다시 청킹하고 규칙 버전을 기록한다."""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "log.txt").write_text(USER_SAMPLE, encoding="utf-8")
    sqlite_path = str(tmp_path / "meta.db")
    repo = _sqlite(sqlite_path)
    from batch.embedding import compute_file_hash

    # 이전 버전으로 처리된 상태: 해시는 같지만 chunker/tokenizer 기록 없음
    repo.save_document("log.txt", str(docs / "log.txt"), compute_file_hash(str(docs / "log.txt")), ".txt",
                       ["log.txt##0"], [["옛토큰"]], [], [])
    repo.close()

    chroma = MagicMock()
    chroma.count.return_value = 1
    chroma.ids_by_doc.return_value = {"log.txt##0"}
    chroma.get_by_ids.return_value = {"ids": ["log.txt##0"], "documents": ["옛 청크 본문"]}
    with patch("batch.batch.DOCUMENTS_DIR", str(docs)), \
         patch("batch.batch.ChromaRepository", return_value=chroma), \
         patch("batch.batch.SQLiteRepository", side_effect=lambda: _sqlite(sqlite_path)), \
         patch("batch.batch.embed_texts", side_effect=lambda texts: [[0.1]] * len(texts)), \
         patch("batch.batch.count_over_limit", return_value=0), \
         patch("batch.batch.model_signature", return_value="sig"):
        from batch.batch import run

        repo = _sqlite(sqlite_path)
        repo.set_embedding_info("sig", 1)
        repo.close()
        assert run(full=False) == 0

    chroma.delete_ids.assert_called_once_with(["log.txt##0"])  # 옛 청크 제거 후 기록 단위로 재처리
    repo = _sqlite(sqlite_path)
    from batch.embedding import CHUNK_SCHEME
    from shared.keyword_search import tokenizer_name

    assert repo.get_kv("chunker") == CHUNK_SCHEME and repo.get_tokenizer() == tokenizer_name()
    assert len(repo.iter_chunk_tokens()) == 3
    repo.close()
