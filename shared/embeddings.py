"""로컬 임베딩 모듈.

환경변수 NH_RAG_EMBEDDING_BACKEND로 백엔드를 선택한다:
- "local": sentence-transformers (권장 모델: nlpai-lab/KURE-v1, 8192토큰)
- "fastembed": ONNX 기반 다국어 모델 (torch 불필요, 폴백용. 128토큰 한도)

모델의 최대 입력 길이를 넘는 텍스트는 잘려서 임베딩되므로, 청크 크기에 맞는 모델을 써야 한다.
"""

import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

from shared.config import (
    EMBED_BATCH_SIZE,
    EMBED_THREADS,
    EMBEDDING_BACKEND,
    EMBEDDING_MODEL_PATH,
    FASTEMBED_CACHE_DIR,
    FASTEMBED_MODEL_NAME,
)

logger = logging.getLogger(__name__)

# 스레드풀/서브프로세스와 함께 쓸 때 huggingface tokenizers의 fork 경고·교착을 방지
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

_model = None
_model_lock = threading.Lock()


def _apply_thread_limit():
    if EMBED_THREADS <= 0:
        return
    os.environ.setdefault("OMP_NUM_THREADS", str(EMBED_THREADS))
    try:
        import torch

        torch.set_num_threads(EMBED_THREADS)
    except Exception:
        pass


def _get_model():
    global _model
    if _model is not None:
        return _model
    with _model_lock:
        if _model is not None:
            return _model
        _apply_thread_limit()
        if EMBEDDING_BACKEND == "fastembed":
            from fastembed import TextEmbedding

            kwargs = {"model_name": FASTEMBED_MODEL_NAME, "cache_dir": FASTEMBED_CACHE_DIR}
            if EMBED_THREADS > 0:
                kwargs["threads"] = EMBED_THREADS
            _model = TextEmbedding(**kwargs)
            logger.info(f"fastembed 모델 로드: {FASTEMBED_MODEL_NAME} (cache={FASTEMBED_CACHE_DIR})")
        else:
            from sentence_transformers import SentenceTransformer

            _model = SentenceTransformer(EMBEDDING_MODEL_PATH, device="cpu")
            logger.info(
                f"sentence-transformers 모델 로드: {EMBEDDING_MODEL_PATH} "
                f"(max_seq_length={getattr(_model, 'max_seq_length', '?')})"
            )
    return _model


def model_signature() -> str:
    """임베딩 모델 식별자. 벡터 DB와 모델 불일치 감지에 사용한다."""
    if EMBEDDING_BACKEND == "fastembed":
        return f"fastembed:{FASTEMBED_MODEL_NAME}"
    return f"local:{os.path.basename(os.path.normpath(EMBEDDING_MODEL_PATH))}"


def max_seq_length() -> int | None:
    """모델의 최대 입력 토큰 수 (알 수 없으면 None)."""
    model = _get_model()
    return getattr(model, "max_seq_length", None)


def count_over_limit(texts: list[str]) -> int:
    """모델 최대 입력 길이를 초과해 잘리는 텍스트 수를 센다 (local 백엔드만)."""
    if EMBEDDING_BACKEND == "fastembed":
        return 0
    model = _get_model()
    limit = getattr(model, "max_seq_length", None)
    tokenizer = getattr(model, "tokenizer", None)
    if not limit or tokenizer is None:
        return 0
    try:
        lengths = [len(ids) for ids in tokenizer(texts, add_special_tokens=True)["input_ids"]]
    except Exception:
        return 0
    return sum(1 for n in lengths if n > limit)


def _embed_impl(texts: list[str]) -> list[list[float]]:
    model = _get_model()
    if EMBEDDING_BACKEND == "fastembed":
        return [e.tolist() for e in model.embed(texts)]
    return model.encode(texts, normalize_embeddings=True, batch_size=EMBED_BATCH_SIZE).tolist()


# torch(OpenMP)는 호출 스레드마다 연산 스레드 묶음을 따로 만들어, 여러 스레드가 번갈아 호출하면
# 서로 CPU를 다투며 질의 임베딩이 수 초로 느려진다. 모든 임베딩을 전용 스레드 하나에서 실행한다.
_EMBED_THREAD_PREFIX = "nh-rag-embed"
_embed_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=_EMBED_THREAD_PREFIX)


def embed_texts(texts: list[str]) -> list[list[float]]:
    """텍스트 리스트를 임베딩 벡터로 변환 (정규화된 벡터)."""
    if threading.current_thread().name.startswith(_EMBED_THREAD_PREFIX):
        return _embed_impl(texts)
    return _embed_executor.submit(_embed_impl, texts).result()


@lru_cache(maxsize=512)
def _embed_query_cached(text: str) -> tuple[float, ...]:
    return tuple(embed_texts([text])[0])


def embed_text(text: str) -> list[float]:
    """단일 텍스트(주로 질의)를 임베딩 벡터로 변환. 동일 질의는 캐시한다."""
    return list(_embed_query_cached(text))
