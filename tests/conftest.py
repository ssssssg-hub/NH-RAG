"""pytest 공통 설정.

모든 테스트 모듈이 import 되기 전에 실행되어, 테스트가 실제 운영 데이터(data/)나
실제 .env의 LLM 설정을 절대 사용하지 않도록 환경변수를 임시 경로/더미 값으로 고정한다.
(load_dotenv는 이미 설정된 환경변수를 덮어쓰지 않으므로 이 값이 우선한다.)
"""

import os
import tempfile

_TMP_ROOT = tempfile.mkdtemp(prefix="nh_rag_test_")

os.environ["NH_RAG_DATA_DIR"] = os.path.join(_TMP_ROOT, "data")
os.environ["NH_RAG_DOCUMENTS_DIR"] = os.path.join(_TMP_ROOT, "documents")
os.environ["NH_RAG_LOG_DIR"] = os.path.join(_TMP_ROOT, "logs")
os.environ["NH_RAG_OPENAI_API_BASE"] = "http://127.0.0.1:9/v1"
os.environ["NH_RAG_OPENAI_API_KEY"] = "test-key"
os.environ["NH_RAG_CHAT_MODEL"] = "test-model"
os.environ["NH_RAG_EMBEDDING_BACKEND"] = "local"
os.environ["NH_RAG_QUERY_KEYWORDS"] = "simple"
os.makedirs(os.environ["NH_RAG_DATA_DIR"], exist_ok=True)
os.makedirs(os.environ["NH_RAG_DOCUMENTS_DIR"], exist_ok=True)
