"""반입 후 설치 점검 (내부망 서버 PC에서 실행).

사용법:
  python -m scripts.check_install           # 전체 점검 (임베딩 모델 로드, LLM 연결 포함, 1~2분)
  python -m scripts.check_install --quick   # 모델 로드/LLM 호출 생략

점검 항목: Python 버전, 패키지 설치/버전, .env 필수값, 임베딩 모델 파일과 로드, 형태소 분석기,
데이터/로그 폴더 쓰기, 문서 폴더, 벡터 DB-모델 일치, LLM 서버 연결, 포트, 화면 파일.
API 키 등 비밀값은 출력하지 않는다. 종료 코드: 0 모두 통과, 1 실패 항목 있음.
"""

import argparse
import importlib
import os
import platform
import socket
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RESULTS: list[tuple[str, str, str]] = []  # (상태, 항목, 상세)


def record(ok, name, detail=""):
    status = "OK" if ok is True else ("WARN" if ok is None else "FAIL")
    RESULTS.append((status, name, detail))
    print(f"[{status:4}] {name}" + (f" - {detail}" if detail else ""), flush=True)
    return ok


def pinned_requirements() -> dict[str, str]:
    pins = {}
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if "==" in line:
            name, ver = line.split("==", 1)
            pins[name.strip()] = ver.strip()
    return pins


def check_python():
    v = sys.version_info
    ok = (v.major, v.minor) in ((3, 11), (3, 12)) and sys.maxsize > 2**32
    record(ok, "Python 버전", f"{platform.python_version()} {platform.architecture()[0]} ({sys.executable})"
           + ("" if ok else " → 3.11 또는 3.12 64bit 필요 (torch 2.2.2가 3.13 미지원)"))


def check_packages():
    from importlib import metadata

    pins = pinned_requirements()
    missing, mismatch = [], []
    for name, ver in pins.items():
        try:
            installed = metadata.version(name)
        except metadata.PackageNotFoundError:
            missing.append(name)
            continue
        if installed != ver:
            mismatch.append(f"{name} {installed}(요구 {ver})")
    if missing:
        record(False, "패키지 설치", "없음: " + ", ".join(missing))
    elif mismatch:
        record(None, "패키지 버전", "다름: " + ", ".join(mismatch))
    else:
        record(True, "패키지 설치/버전", f"{len(pins)}개 일치")
    for mod in ("fastapi", "uvicorn", "sse_starlette", "openai", "chromadb", "pypdf", "olefile",
                "langchain_text_splitters", "kiwipiepy", "torch", "sentence_transformers"):
        try:
            importlib.import_module(mod)
        except Exception as e:
            record(False, f"import {mod}", f"{type(e).__name__}: {e}")


def check_env():
    env_file = ROOT / ".env"
    if not env_file.exists():
        record(False, ".env 파일", f"{env_file} 없음 (README 참고)")
        return False
    from dotenv import load_dotenv

    load_dotenv(env_file)
    missing = [k for k in ("NH_RAG_OPENAI_API_BASE", "NH_RAG_OPENAI_API_KEY", "NH_RAG_CHAT_MODEL") if not os.getenv(k)]
    if missing:
        record(False, ".env 필수값", "없음: " + ", ".join(missing))
        return False
    record(True, ".env 필수값", f"API_BASE={os.getenv('NH_RAG_OPENAI_API_BASE')} MODEL={os.getenv('NH_RAG_CHAT_MODEL')} (키는 표시 안 함)")
    return True


def check_dirs(cfg):
    for label, path in (("데이터 폴더", cfg.DATA_DIR), ("로그 폴더", cfg.LOG_DIR)):
        try:
            os.makedirs(path, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path, delete=True):
                pass
            record(True, f"{label} 쓰기", path)
        except Exception as e:
            record(False, f"{label} 쓰기", f"{path}: {e}")
    docs = Path(cfg.DOCUMENTS_DIR)
    if not docs.is_dir():
        record(False, "문서 폴더", f"{docs} 없음")
        return
    files = [p for p in docs.rglob("*") if p.is_file() and not p.name.startswith(("~$", "."))]
    supported = [p for p in files if p.suffix.lower() in cfg.SUPPORTED_EXTENSIONS]
    record(True if supported else None, "문서 폴더",
           f"{docs} · 지원 형식 {len(supported)}개 / 전체 {len(files)}개" + ("" if supported else " (문서를 넣고 배치를 실행하세요)"))
    if str(docs).startswith("\\\\") or str(Path(cfg.DATA_DIR)).startswith("\\\\"):
        record(None, "네트워크 경로", "data/ 또는 documents/가 네트워크 드라이브입니다. SQLite는 로컬 디스크에 두세요.")


def check_model(cfg, quick: bool):
    if cfg.EMBEDDING_BACKEND != "local":
        record(None, "임베딩 모델", f"backend={cfg.EMBEDDING_BACKEND} (local 아님, 점검 생략)")
        return
    path = Path(cfg.EMBEDDING_MODEL_PATH)
    need = ["config.json", "model.safetensors", "tokenizer.json", "modules.json"]
    lacking = [n for n in need if not (path / n).exists()]
    if lacking:
        record(False, "임베딩 모델 파일", f"{path} 에 없음: {', '.join(lacking)}")
        return
    size_gb = (path / "model.safetensors").stat().st_size / 1e9
    record(True, "임베딩 모델 파일", f"{path} ({size_gb:.2f}GB)")
    if quick:
        return
    try:
        from shared.embeddings import embed_text, max_seq_length

        t = time.perf_counter()
        vec = embed_text("내부망 설치 점검용 문장입니다.")
        record(True, "임베딩 모델 로드/추론", f"차원 {len(vec)}, 최대 토큰 {max_seq_length()}, {time.perf_counter() - t:.1f}초(로드 포함)")
    except Exception as e:
        record(False, "임베딩 모델 로드/추론", f"{type(e).__name__}: {e}")


def check_kiwi():
    try:
        from shared.keyword_search import tokenize

        tokens = tokenize("출장비 정산 규정을 알려주세요")
        record(bool(tokens), "형태소 분석기(Kiwi)", " ".join(tokens[:8]))
    except Exception as e:
        record(False, "형태소 분석기(Kiwi)", f"{type(e).__name__}: {e} (kiwipiepy_model 설치 확인)")


def check_index(cfg):
    try:
        from shared.db import ChromaRepository, SQLiteRepository
        from shared.embeddings import model_signature

        repo = SQLiteRepository(cfg.SQLITE_DB_PATH)
        try:
            info = repo.get_embedding_info()
            counts = repo.status_summary(recent_runs=0)["counts"]
        finally:
            repo.close()
        chunks = ChromaRepository().count()
        docs = counts.get("embedded", 0) + counts.get("partial", 0)
        if info and info.get("signature") != model_signature():
            record(False, "벡터 DB-모델 일치", f"DB={info.get('signature')} 현재={model_signature()} → python -m batch.batch --full 필요")
        elif chunks and not info:
            record(False, "벡터 DB-모델 일치", "이전 버전 데이터 → python -m batch.batch --full 필요")
        else:
            record(True if docs else None, "검색 데이터", f"문서 {docs}건, 청크 {chunks}개"
                   + ("" if docs else " (아직 배치 미실행: python -m batch.batch)"))
    except Exception as e:
        record(False, "검색 데이터", f"{type(e).__name__}: {e}")


def check_llm(cfg):
    try:
        from openai import OpenAI

        client = OpenAI(base_url=cfg.OPENAI_API_BASE, api_key=cfg.OPENAI_API_KEY, timeout=30, max_retries=0)
        t = time.perf_counter()
        r = client.chat.completions.create(model=cfg.OPENAI_CHAT_MODEL, max_tokens=64, temperature=0,
                                           messages=[{"role": "user", "content": "'확인'이라고만 답하세요."}])
        text = (r.choices[0].message.content or "").strip()
        record(True, "LLM 서버 연결", f"{time.perf_counter() - t:.1f}초, 응답: {text[:30]!r}")
    except Exception as e:
        record(False, "LLM 서버 연결", f"{type(e).__name__}: {str(e)[:200]}")


def check_port(cfg):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        in_use = s.connect_ex(("127.0.0.1", cfg.SERVER_PORT)) == 0
    record(None if in_use else True, "서버 포트",
           f"{cfg.SERVER_PORT} " + ("사용 중 (NH-RAG 서버가 이미 실행 중이거나 다른 프로그램이 사용 중)" if in_use else "사용 가능")
           + " · 다른 PC에서 접속하려면 Windows 방화벽 인바운드 허용 필요")


def check_frontend():
    need = ["index.html", "js/app.js", "js/lib/marked.esm.js", "fonts/PretendardVariable.woff2", "css/base.css"]
    lacking = [n for n in need if not (ROOT / "frontend" / n).exists()]
    record(not lacking, "화면 파일", "정상" if not lacking else "없음: " + ", ".join(lacking))


def main():
    parser = argparse.ArgumentParser(description="NH-RAG 설치 점검")
    parser.add_argument("--quick", action="store_true", help="모델 로드/LLM 호출 생략")
    args = parser.parse_args()

    print("NH-RAG 설치 점검\n")
    check_python()
    check_packages()
    if check_env():
        from shared import config as cfg

        check_dirs(cfg)
        check_frontend()
        check_model(cfg, args.quick)
        check_kiwi()
        check_index(cfg)
        if not args.quick:
            check_llm(cfg)
        check_port(cfg)

    fails = [r for r in RESULTS if r[0] == "FAIL"]
    warns = [r for r in RESULTS if r[0] == "WARN"]
    print(f"\n결과: 실패 {len(fails)} · 주의 {len(warns)} · 통과 {len(RESULTS) - len(fails) - len(warns)}")
    sys.exit(1 if fails else 0)


if __name__ == "__main__":
    main()
