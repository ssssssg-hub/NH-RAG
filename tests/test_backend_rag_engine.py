"""backend/rag_engine.py 테스트."""

from unittest.mock import MagicMock, patch



def _make_engine(mock_chroma=None, mock_graph=None):
    with patch("backend.rag_engine.ChromaRepository") as chroma_cls, \
         patch("backend.rag_engine.GraphRepository") as graph_cls, \
         patch("backend.rag_engine.OpenAI"), patch("backend.rag_engine.AsyncOpenAI"):
        chroma = mock_chroma or MagicMock()
        chroma.count.return_value = 0
        chroma_cls.return_value = chroma
        graph_cls.return_value = mock_graph or MagicMock(search_related=MagicMock(return_value=[]))
        from backend.rag_engine import RAGEngine

        engine = RAGEngine()
    engine._keywords = MagicMock(search=MagicMock(return_value=[]))
    return engine


def _vector(docs, metas, dists=None):
    return {"documents": [docs], "metadatas": [metas], "distances": [dists or [0.1] * len(docs)]}


@patch("backend.rag_engine.embed_text", return_value=[0.1, 0.2])
def test_search_returns_context_and_sources(_):
    chroma = MagicMock()
    chroma.search.return_value = _vector(["문서 내용입니다"], [{"doc_id": "doc1", "chunk_index": 0, "file_name": "test.txt"}])
    engine = _make_engine(chroma)

    context, sources = engine.search("테스트 질문")

    assert "문서 내용" in context
    assert "[문서 1: test.txt]" in context
    assert sources[0].file_name == "test.txt"
    assert sources[0].index == 1
    assert sources[0].doc_id == "doc1"


@patch("backend.rag_engine.embed_text", side_effect=Exception("임베딩 실패"))
def test_search_survives_vector_failure(_):
    engine = _make_engine()
    context, sources = engine.search("테스트")
    assert context == ""
    assert sources == []


def test_merge_graph_brings_in_new_document():
    """Graph가 찾은 문서가 Vector 후보에 없으면 그 문서의 청크를 보충해 컨텍스트에 포함한다."""
    chroma = MagicMock()
    chroma.search_in_doc.return_value = _vector(["그래프 문서 청크"], [{"doc_id": "g.txt", "chunk_index": 3, "file_name": "g.txt"}])
    engine = _make_engine(chroma)
    vector = _vector(
        [f"벡터 {i}" for i in range(5)],
        [{"doc_id": f"v{i}.txt", "chunk_index": 0, "file_name": f"v{i}.txt"} for i in range(5)],
    )
    graph = [{"source": "A", "rel_type": "USES", "target": "B", "doc_id": "g.txt"}]

    context, sources = engine._merge_results(vector, graph, [], [0.1])

    assert "그래프 문서 청크" in context
    assert any(s.doc_id == "g.txt" for s in sources)
    assert "[관련 지식 그래프]" in context


def test_merge_bm25_adds_chunks_and_ranks_deterministically():
    chroma = MagicMock()
    chroma.get_by_ids.return_value = {
        "ids": ["k.txt##0"], "documents": ["키워드 청크"], "metadatas": [{"doc_id": "k.txt", "chunk_index": 0, "file_name": "k.txt"}],
    }
    engine = _make_engine(chroma)
    vector = _vector(["벡터"], [{"doc_id": "v.txt", "chunk_index": 0, "file_name": "v.txt"}])
    bm25 = [("k.txt##0", "k.txt", 3.2), ("v.txt##0", "v.txt", 1.0)]

    ctx1, src1 = engine._merge_results(vector, [], bm25, None)
    ctx2, src2 = engine._merge_results(vector, [], bm25, None)

    assert ctx1 == ctx2
    # v.txt는 Vector 1위 + BM25 2위로 가장 높은 점수
    assert src1[0].doc_id == "v.txt"
    assert "키워드 청크" in ctx1


def test_merge_same_file_name_in_different_folders_kept_separate():
    engine = _make_engine()
    vector = _vector(
        ["A 규정", "B 규정"],
        [{"doc_id": "a/규정.txt", "chunk_index": 0, "file_name": "규정.txt"},
         {"doc_id": "b/규정.txt", "chunk_index": 0, "file_name": "규정.txt"}],
    )
    _, sources = engine._merge_results(vector, [], [], None)
    assert [s.doc_id for s in sources] == ["a/규정.txt", "b/규정.txt"]


def test_merge_max_distance_filters_irrelevant(monkeypatch):
    import backend.rag_engine as mod

    monkeypatch.setattr(mod, "MAX_DISTANCE", 0.5)
    engine = _make_engine()
    vector = _vector(["무관한 청크"], [{"doc_id": "x", "chunk_index": 0, "file_name": "x"}], [0.9])
    context, sources = engine._merge_results(vector, [], [], None)
    assert context == ""
    assert sources == []


def test_build_messages_single_system_and_no_duplicate_query():
    from backend.rag_engine import RAGEngine

    history = [{"role": "user", "content": "이전 질문"}, {"role": "assistant", "content": "이전 답변"}]
    messages = RAGEngine.build_messages("현재 질문", "컨텍스트", history)

    assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
    assert "[참조 문서]" in messages[0]["content"]
    assert sum(1 for m in messages if m["content"] == "현재 질문") == 1


def test_build_messages_without_context_uses_no_context_prompt():
    from backend.rag_engine import NO_CONTEXT_PROMPT, RAGEngine

    messages = RAGEngine.build_messages("질문", "", [])
    assert messages[0]["content"] == NO_CONTEXT_PROMPT


def test_trim_history_respects_budget_and_turns():
    from backend.rag_engine import _trim_history

    history = []
    for i in range(30):
        history += [{"role": "user", "content": f"q{i}"}, {"role": "assistant", "content": "a" * 100}]
    trimmed = _trim_history(history, max_turns=20, char_budget=500)
    assert trimmed[0]["role"] == "user"
    assert sum(len(m["content"]) for m in trimmed) <= 500 + 100
    assert trimmed[-1]["content"] == "a" * 100
    assert len(_trim_history(history, max_turns=20, char_budget=10**9)) == 40


async def test_generate_stream_yields_tokens_and_closes_stream():
    engine = _make_engine()

    class Delta:
        def __init__(self, c):
            self.content = c

    class Choice:
        def __init__(self, c):
            self.delta = Delta(c)

    class Chunk:
        def __init__(self, c):
            self.choices = [Choice(c)]

    class Stream:
        closed = False

        def __aiter__(self):
            async def gen():
                for c in ["안", "녕"]:
                    yield Chunk(c)
            return gen()

        async def close(self):
            Stream.closed = True

    async def create(**kwargs):
        return Stream()

    engine._llm = MagicMock()
    engine._llm.chat.completions.create = create
    events = [e async for e in engine.generate_stream("q", "ctx", [])]

    assert [e["data"] for e in events] == ["안", "녕"]
    assert Stream.closed


async def test_generate_stream_error_event():
    engine = _make_engine()

    async def create(**kwargs):
        raise RuntimeError("down")

    engine._llm = MagicMock()
    engine._llm.chat.completions.create = create
    events = [e async for e in engine.generate_stream("q", "", [])]
    assert events == [{"event": "error", "data": "응답 생성에 실패했습니다. 다시 시도해주세요."}]


def test_needs_rewrite_only_for_context_dependent_questions():
    from backend.rag_engine import needs_rewrite

    history = [{"role": "user", "content": "휴가 규정 알려줘"}, {"role": "assistant", "content": "15일입니다"}]
    assert not needs_rewrite("숙박비 한도가 얼마야?", history)
    assert not needs_rewrite("숙박비 한도가 얼마야?", [])
    assert needs_rewrite("그거 더 자세히 알려줘", history)
    assert needs_rewrite("예외는?", history)
    assert needs_rewrite("그럼 경조 휴가는 며칠이야?", history)
    assert needs_rewrite("그 규정의 적용 대상은?", history)
    # 자립적인 질문은 LLM 재작성 호출을 하지 않는다
    assert not needs_rewrite("같이 쓰는 회의실 예약 방법 알려줘", history)
    assert not needs_rewrite("연차 또는 반차 신청 절차가 뭐야?", history)
    assert needs_rewrite("숙박비 한도가 얼마야?", history, mode="always")
    assert not needs_rewrite("그거 알려줘", history, mode="never")
