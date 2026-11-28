"""사내 용어 동의어(용어 그래프) + 추론형 LLM 응답 처리 테스트."""

import sqlite3
from collections import Counter
from unittest.mock import MagicMock, patch

import numpy as np

from shared.terms import (
    TermDictionary,
    describe_for_prompt,
    init_schema,
    load_groups,
    merge_manual,
    pair_key,
    parse_manual,
    save_groups,
)

GROUPS = [
    {"terms": ["통합업무시스템", "계정계", "통업시"], "canonical": "통합업무시스템", "source": "llm"},
    {"terms": ["인터넷뱅킹", "인뱅", "IB"], "canonical": "인터넷뱅킹", "source": "definition"},
    {"terms": ["정보계", "정보계시스템"], "canonical": "정보계", "source": "llm"},
]


def test_expand_finds_aliases_including_partial_and_acronyms():
    d = TermDictionary(GROUPS)
    e = d.expand("업무시스템 로그인이 안 된대요")  # 부분 일치: "업무시스템" ⊂ "통합업무시스템"
    assert e == [{"term": "업무시스템", "canonical": "통합업무시스템", "aliases": ["통합업무시스템", "계정계", "통업시"]}]
    assert d.expand("계정계 화면 느림")[0]["aliases"] == ["통합업무시스템", "통업시"]
    assert {x["term"] for x in d.expand("통업시랑 IB 둘 다 안됨")} == {"통업시", "IB"}
    assert d.expand("library 오류") == []  # 영문 약어는 단어 경계에서만
    # 비슷한 이름의 다른 대상과 섞이지 않는다
    assert [x["canonical"] for x in d.expand("정보계 로그인")] == ["정보계"]
    assert "계정계" in describe_for_prompt(d.expand("통업시 오류"))


def test_manual_dictionary_merges_and_blocks(tmp_path):
    path = tmp_path / "synonyms.txt"
    path.write_text("# 주석\n통합업무시스템 = 통업시 = 코어뱅킹\n주택담보대출, 주담대\n계정계 != 정보계\n", encoding="utf-8")
    groups, blocked = parse_manual(str(path))
    assert groups == [["통합업무시스템", "통업시", "코어뱅킹"], ["주택담보대출", "주담대"]]
    assert pair_key("정보계", "계정계") in blocked
    merged = merge_manual(GROUPS, groups)
    core = next(g for g in merged if g["canonical"] == "통합업무시스템")
    assert set(core["terms"]) == {"통합업무시스템", "통업시", "코어뱅킹", "계정계"} and core["source"] == "manual"


def test_groups_round_trip_sqlite():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    save_groups(conn, GROUPS)
    loaded = load_groups(conn)
    assert sorted(g["canonical"] for g in loaded) == ["인터넷뱅킹", "정보계", "통합업무시스템"]
    assert TermDictionary.load(conn).expand("인뱅 장애")[0]["canonical"] == "인터넷뱅킹"


def test_abbreviation_rule_and_term_extraction():
    from batch.term_discovery import chunk_terms, is_abbreviation

    assert is_abbreviation("통업시", "통합업무시스템")
    assert is_abbreviation("주담대", "주택담보대출")
    assert is_abbreviation("인뱅", "인터넷뱅킹")
    assert not is_abbreviation("계정계", "통합업무시스템")
    assert not is_abbreviation("통장", "통합업무시스템")
    terms = chunk_terms("강남지점 김민수계장\n통업시 로그인이 안 된다는 문의\n영업점단말 출력 오류, GW에서 결재")
    assert {"통업시", "로그인", "영업점단말", "GW"} <= terms
    assert "된다는" not in terms  # 용언은 용어가 아니다


def test_build_groups_respects_block_and_size_cap():
    from batch.term_discovery import build_groups

    edges = [("통합업무시스템", "계정계", "llm"), ("계정계", "정보계", "llm"), ("통합업무시스템", "통업시", "definition")]
    groups = build_groups(edges, manual=[], blocked={pair_key("계정계", "정보계")}, df=Counter({"통합업무시스템": 10}),
                          display={}, max_size=8)
    assert len(groups) == 1 and set(groups[0]["terms"]) == {"통합업무시스템", "계정계", "통업시"}
    # 크기 상한: 잘못된 판정이 연쇄로 큰 그룹을 만들지 않는다
    chain = [(f"용어{i}", f"용어{i + 1}", "llm") for i in range(10)]
    assert all(len(g["terms"]) <= 3 for g in build_groups(chain, [], set(), Counter(), {}, max_size=3))


def test_discover_uses_definitions_and_cached_llm_verdicts():
    """정의 문형은 바로 채택, 약어/문맥 후보는 LLM 판정 후 채택, 판정은 저장돼 다음 실행에서 다시 묻지 않는다."""
    import batch.term_discovery as td

    texts = (["통합업무시스템(이하 통업시)은 핵심 거래 시스템이다."]
             + [f"계정계 마감 원장 불일치 문의 {i}" for i in range(4)]
             + [f"통합업무시스템 마감 원장 대사 문의 {i}" for i in range(4)]
             + [f"그룹웨어 전자결재 상신 오류 {i}" for i in range(4)])
    rng = np.random.default_rng(0)
    base = {"계정계": rng.normal(size=8), "통합업무시스템": None, "그룹웨어": rng.normal(size=8)}
    base["통합업무시스템"] = base["계정계"] + rng.normal(scale=0.05, size=8)
    embs = []
    for t in texts:
        key = next((k for k in base if k in t), "통합업무시스템")
        embs.append(base[key] + rng.normal(scale=0.05, size=8))
    chroma = MagicMock()
    chroma.iter_all.return_value = [{"ids": [str(i) for i in range(len(texts))], "documents": texts, "embeddings": embs}]
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    init_schema(conn)

    asked = []

    def fake_verify(pairs, *_args, **_kw):
        asked.extend(pairs)
        return {p: {"계정계", "통합업무시스템"} == set(p) or {"계정계", "통업시"} == set(p) for p in pairs}

    with patch.object(td, "verify_pairs", side_effect=fake_verify), patch.object(td, "SYNONYMS_PATH", None):
        td.discover(chroma, conn, log=lambda m: None)
        first_asked = len(asked)
        groups = load_groups(conn)
        td.discover(chroma, conn, log=lambda m: None)
    core = next(g for g in groups if "통업시" in g["terms"])
    assert set(core["terms"]) >= {"통합업무시스템", "통업시", "계정계"}
    assert all("그룹웨어" not in g["terms"] for g in groups)
    assert len(asked) == first_asked  # 두 번째 실행은 캐시된 판정을 사용


def test_search_merge_prefers_records_of_the_queried_entity():
    with patch("backend.rag_engine.ChromaRepository") as chroma_cls, \
         patch("backend.rag_engine.GraphRepository") as graph_cls, \
         patch("backend.rag_engine.OpenAI"), patch("backend.rag_engine.AsyncOpenAI"):
        chroma_cls.return_value = MagicMock(count=MagicMock(return_value=0))
        graph_cls.return_value = MagicMock(search_related=MagicMock(return_value=[]))
        from backend.rag_engine import RAGEngine

        engine = RAGEngine()
    rows = [(f"r{i}", f"정보계 로그인 오류 사례 {i}", {"doc_id": "d", "file_name": "d", "record": 1}) for i in range(20)]
    rows.append(("core", "계정계 로그인 오류 사례", {"doc_id": "d", "file_name": "d", "record": 1}))
    results = {"ids": [[r[0] for r in rows]], "documents": [[r[1] for r in rows]],
               "metadatas": [[r[2] for r in rows]], "distances": [[0.2] * len(rows)]}
    context, _ = engine._merge_results(results, [], [], None, None, ["업무시스템", "통합업무시스템", "계정계", "통업시"])
    parts = context.split("\n\n")
    assert "계정계 로그인 오류 사례" in parts[0]  # 질문 대상(별칭 포함) 기록이 먼저
    assert len(parts) <= 1 + 5  # 대상과 무관한 기록은 5건까지만


def test_query_variants_replace_term_with_aliases():
    from backend.rag_engine import RAGEngine

    d = TermDictionary(GROUPS)
    q = "업무시스템 로그인이 안 된대요"
    variants = RAGEngine._query_variants(q, d.expand(q))
    assert variants[0] == "통합업무시스템 로그인이 안 된대요" and len(variants) == 2


def test_think_blocks_are_removed_from_stream_and_json():
    from shared.llm_text import ThinkFilter, strip_reasoning

    f = ThinkFilter()
    out = "".join(f.feed(t) for t in ["<th", "ink>고민 중", "...</thi", "nk>\n\n정답", "입니다"]) + f.flush()
    assert out == "정답입니다"
    g = ThinkFilter()
    assert "".join(g.feed(t) for t in ["바로 ", "답변"]) + g.flush() == "바로 답변"
    assert strip_reasoning('<think>[1,2] 생각</think>[{"id": 1, "same": true}]') == '[{"id": 1, "same": true}]'
    assert strip_reasoning("<think>끝나지 않은 추론") == ""
