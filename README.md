# NH-RAG

내부망 환경에서 사내 문서를 기반으로 질의응답하는 RAG(Retrieval-Augmented Generation) 채팅 서비스

Vector(ChromaDB) + BM25 키워드(Kiwi 형태소) + Graph(SQLite 지식 그래프) 하이브리드 검색을 RRF(Reciprocal Rank Fusion)로 결합해 문서를 찾고, LLM 스트리밍 응답을 제공함.
GPU가 없는 일반 PC(CPU, RAM 32GB)를 서버로 쓰는 내부망 환경을 기준으로 설계됨.

## 주요 기능

- **하이브리드 검색**: Vector(의미) + BM25(정확한 용어) + Graph(엔티티 관계) 3종 병렬 검색, RRF(k=60) 결합
- **SSE 스트리밍 응답**: 비동기 스트리밍으로 동시 사용자 간 블로킹 없음, 중지 시 LLM 생성도 중단
- **출처 표시**: `[n] 파일명 (p.페이지)` 형태로 답변보다 먼저 표시, 클릭 시 원문 보기(발췌 위치 강조)
- **문서 형식**: `.txt` `.csv` `.md` `.pdf`(텍스트 PDF) `.hwp` `.hwpx`
- **자동 엔티티 추출**: 배치에서 LLM으로 엔티티/관계를 추출해 지식 그래프 구축 (병렬 호출)
- **증분 임베딩**: SHA-256 해시 기반 변경 감지, 실패 문서는 다음 실행에서 자동 재시도
- **대화 이력**: SQLite에 저장되어 서버를 재시작해도 유지, 같은 탭에서 새로고침하면 복원 (최근 20턴)
- **답변 피드백**: 👍/👎 + 의견 수집, 평가셋 후보로 내보내기
- **안정적인 화면**: 무응답 감시, 끊김/오류/지연 안내와 [다시 시도], 세션 만료 안내, 서버 연결 확인
- **Graceful Degradation**: 일부 검색기가 실패해도 나머지 결과로 답변
- **무중단 배치**: 서버가 켜진 상태에서 배치를 실행해도 충돌 없이 30초 안에 새 문서가 반영됨

## 프로젝트 구조

```
nh-rag/
├── shared/                  # 공통 모듈
│   ├── config.py            # 환경변수 기반 설정 관리
│   ├── db.py                # ChromaDB, SQLite(메타/토큰/배치 이력) Repository
│   ├── graph_store.py       # SQLite 지식 그래프 (1-hop 관계 검색)
│   ├── keyword_search.py    # Kiwi 형태소 토큰화 + BM25 색인
│   ├── parsers.py           # 문서 파서 (txt/csv/md/pdf/hwp/hwpx)
│   ├── embeddings.py        # 로컬 임베딩 (sentence-transformers / fastembed)
│   └── logging_setup.py     # 콘솔 + 날짜별 회전 로그 파일
├── backend/                 # FastAPI 백엔드
│   ├── app.py               # API 서버 (SSE, 피드백, 원문 보기, 정적 파일 서빙)
│   ├── rag_engine.py        # RAG 검색 엔진 (Vector+BM25+Graph+RRF+LLM)
│   └── session_store.py     # 대화 세션/메시지/피드백 저장소 (SQLite)
├── batch/                   # 문서 임베딩 배치
│   ├── batch.py             # CLI 진입점 (--full, --status)
│   ├── embedding.py         # 청킹, 엔티티 추출, 변경 감지
│   └── run_embedding.bat    # Windows 수동 실행 / 작업 스케줄러용 스크립트
├── frontend/                # VanillaJS 프론트엔드 (ES Modules, 외부 CDN 없음)
│   ├── fonts/               # Pretendard(OFL-1.1) 폰트 + 라이선스 (내부망용 로컬 파일)
│   ├── css/base.css         # 디자인 토큰 (색·글꼴·라이트/다크 테마)
│   └── js/
│       ├── icons.js         # Lucide 아이콘(ISC) 인라인 SVG
│       └── components/      # api, ChatArea, MessageInput, Sources, DocViewer, Header
├── scripts/
│   ├── check_install.py     # 반입 후 설치 점검 (python -m scripts.check_install)
│   ├── eval_retrieval.py    # 검색 품질 평가 (hit@k, MRR, 지연)
│   └── export_feedback.py   # 피드백 내보내기
├── tests/                   # 단위 테스트 (+ tests/eval/qa.jsonl 평가셋)
├── documents/               # 임베딩 대상 문서 디렉토리
├── models/                  # 임베딩 모델, Kiwi 사용자 사전 (git 제외)
├── data/                    # 런타임 데이터 (git 제외)
│   ├── nh_rag.db            #   문서 메타 + 키워드 토큰 + 지식 그래프 + 배치 이력
│   ├── nh_rag_chat.db       #   대화 세션 + 피드백
│   └── chromadb/            #   벡터 DB
├── logs/                    # server.log, batch.log, batch_scheduled.log, server_console.log (git 제외)
├── run_server.bat           # Windows 서버 실행 (더블클릭 / 작업 스케줄러 --scheduled)
└── requirements.txt         # 버전 고정
```

## 기술 스택

| 구분        | 기술                                                          |
| ----------- | ------------------------------------------------------------- |
| Backend     | Python 3.11, FastAPI, uvicorn, sse-starlette                  |
| Vector DB   | ChromaDB (임베디드, 코사인 유사도)                            |
| 키워드 검색 | kiwipiepy (한국어 형태소) + BM25 (자체 구현 메모리 역색인)    |
| Graph / 메타| SQLite (WAL 모드, 서버·배치 동시 접근)                        |
| LLM         | OpenAI 호환 API (채팅/엔티티 추출/질의 재작성)                |
| Embedding   | sentence-transformers + `nlpai-lab/KURE-v1` (로컬, CPU)       |
| 문서 처리   | LangChain 로더/분할기, pypdf, olefile                         |
| Frontend    | VanillaJS (ES Modules), 순수 CSS, marked (로컬 번들)          |
| 테스트      | pytest, pytest-asyncio                                        |

## 아키텍처

### 검색 흐름 (RAG Pipeline)

```
사용자 질의
    │
    ├─(멀티턴)→ LLM 질의 재작성 (대명사/생략 해소)
    │
    ├──→ 질의 임베딩 ──→ ChromaDB 코사인 유사도 ──────→ 후보 청크 30 ─┐
    │        └─(질문에 날짜/지점)→ 조건에 맞는 기록만 벡터 검색 ─────────┤
    ├──→ Kiwi 형태소 + 음절 2-gram ──→ BM25 키워드 검색 ─→ 후보 청크 30 ─┤ 병렬
    └──→ Kiwi 명사 키워드 ──→ SQLite 그래프 1-hop ──→ 관련 문서/관계 ─┤
                                                                       ▼
              RRF (K=60) 결합 → 컨텍스트: 일반 문서 5청크 / 짧은 기록은 8,000자 안에서 최대 30건
                                                                       │
                         System Prompt + [문서 n] 라벨 컨텍스트 + 대화 이력 + 질의
                                                                       ▼
                                                 LLM 비동기 스트리밍 응답 (SSE)
```

단일 질문은 답변 생성 전 LLM 호출이 없어 검색이 수백 ms 안에 끝남.

### 사내 용어 동의어 (용어 그래프)

사내에서는 같은 대상을 여러 이름으로 부른다 (예: 통합업무시스템 = 계정계 = 통업시, 인터넷뱅킹 = 인뱅 = IB).
임베딩 모델은 사내 약어/별칭을 학습한 적이 없어 의미가 가깝게 잡히지 않고, 키워드 검색은 글자가 달라 못 찾는다.
그래서 배치 마지막 단계에서 **문서로부터 동의어 그룹을 자동으로 만들고**(`batch/term_discovery.py`), 검색할 때 질문 속 용어를
그룹의 다른 이름으로 확장한다(`shared/terms.py`).

```
[배치] 청크 어절 → 조사 제거 → 용어 사전 (형태소 분석기가 모르는 약어도 그대로 살림)
   ├─ 정의 문형: "A(이하 B)" → 바로 채택 / "A(B)", "B라고도 부른다", "줄여서 B" → 후보
   ├─ 약어 규칙: 통(합)업(무)시(스템) → 통업시, 주(택)담(보)대(출) → 주담대 → 후보
   ├─ 문맥 유사: 용어 고유 문맥 벡터(등장 청크 평균 - 전체 평균)가 가깝고 같은 기록에 함께 안 나오는 쌍 → 후보
   │            영문 약어(GW, IB)·짧은 사내 약어(계정계)는 기준을 낮춰 가장 가까운 용어 몇 개를 후보로
   ├─ 같은 핵심어: 창구단말 ↔ 영업점단말 → 후보
   └─ 후보 쌍만 사내 LLM이 "같은 대상의 다른 이름인가" 판정 (사용 예와 함께, 10쌍씩. 판정은 저장해 다시 묻지 않음)
        → 관리자 사전 + 정의 + LLM 판정으로 그룹 구성 (관리자 차단 쌍 제외, 그룹 크기 상한)

[검색] 질문 "업무시스템 로그인이 안 된대요" → 업무시스템 ⊂ 통합업무시스템 그룹 → 계정계·통업시
   ├─ BM25: 질문 + 다른 이름들
   ├─ Vector: 원 질문 + 이름을 바꾼 질문 2개 ("통합업무시스템 로그인이…", "계정계 로그인이…")
   ├─ Graph: 키워드 + 다른 이름들
   ├─ 결합: 그 대상(어떤 이름이든)이 적힌 기록을 우선, 무관한 기록은 5건까지만
   └─ LLM: [용어 안내] 질문의 '업무시스템'은 사내에서 '통합업무시스템', '계정계', '통업시'로도 불립니다.
화면: 답변 위에 "함께 찾은 용어 업무시스템 → 통합업무시스템, 계정계, 통업시"
```

측정(가상 IT 문의 기록 596건, 시스템 10개가 기록마다 다른 이름으로 적힘, 정의 문서 없음):

| 지표 | 기존 | 용어 그래프 적용 |
| --- | --- | --- |
| 질문과 **다른 이름**으로 적힌 관련 기록 회수율 | 86% | **100%** |
| 컨텍스트 중 다른 시스템 기록 비율 | 52% | **6%** |
| 순위 품질 (R-정밀도) | 46% | **89%** |

(자동 발견은 정답 쌍 16개 중 15개를 후보로 찾았고 10개 그룹을 모두 복원. 이 측정의 판정은 정답표로 대신했으므로,
실제 사내 LLM의 판정 품질은 반입 후 `python -m batch.batch --terms`로 확인할 것)

**관리자 사전** `models/synonyms.txt` (UTF-8 또는 CP949, 서버 재시작 없이 30초 안에 반영):

```
# 같은 대상 (첫 번째가 대표 이름)
통합업무시스템 = 계정계 = 통업시
인터넷뱅킹, 인뱅, IB
# 자동으로 잘못 묶인 쌍 분리
계정계 != 정보계
```

- `python -m batch.batch --terms`: 현재 동의어 그룹과 근거(관리자 사전/문서 정의/LLM 판정) 출력
- 후보가 많으면 실행당 `NH_RAG_TERM_VERIFY_MAX`쌍씩 판정하고 나머지는 다음 실행에서 이어서 판정
- LLM이 응답하지 않아도 배치는 성공하며, 정의 문형·관리자 사전으로 만든 그룹은 그대로 쓰인다

### 집계 질문 · 정확 일치 · 제목 경로

검색(RAG)은 관련도 상위 일부만 가져오므로 건수·전체 목록·정확한 코드 질문에 약하다. 이 세 가지는 검색과 별도로 처리해
LLM에 사실 블록으로 먼저 준다.

| 질문 | 처리 | LLM에 주는 블록 |
| --- | --- | --- |
| "이번 달 OTP 문의 몇 건?", "12월 지점별 카드 분실 건수", "가장 많이 들어온 문의 유형", "12/7 강남지점 문의 전부" | 기록 꼬리표 표(`record_index`)에서 **직접 센다**. 조건: 날짜/월(이번 달·지난달·오늘·어제 포함)·지점·포함 단어·동의어·코드. 묶음: 지점별/월별/일별/분류별 (`shared/aggregate.py`) | `[집계 결과]` 조건, 건수, 묶음별 건수, (목록 요청 시) 기록 목록. 건수는 이 숫자를 그대로 쓰게 지시 |
| 오류코드 `E-1023`, 문서번호 `KB2024-113`, 조항 `제12조의2`, 따옴표 문구 | 청크 원문에서 **글자 그대로** 찾는다(grep). 코드는 구분 기호·대소문자 무시(`e1023` = `E-1023`), 다른 코드의 일부는 제외(`E-10235`, `제12조의2`≠`제12조`) (`shared/exact_search.py`) | `[정확 일치 검색]` 대상별 건수. 없으면 "문서에 없음 → 추측 금지" |
| 규정·매뉴얼 | 청크 앞에 `[문서명 > 장 > 조]` 제목 경로를 붙여 임베딩·키워드 색인 (마크다운 `#` 제목, "제1장/제3조(목적)/1. 개요" 번호 제목 인식) | 청크 라벨에 제목 경로가 함께 보임 (원문 발췌·강조에서는 제외) |

- 가상 기록 443건 측정: 집계 5종(월+단어, 월+지점, 지점별, 날짜+지점 목록, 유형 순위)이 정답과 모두 일치.
  정확 일치는 비슷한 코드(E-1023/E-1024/E-1203, 제12조/제12조의2) 사이에서 정답 항목을 1순위로 올리고, 없는 코드는 "없음"으로 알림.
- 분류 열이 없는 txt 기록에서 "유형별"을 물으면 건수 대신 기록 목록을 주고 LLM이 유형을 정리하게 한다(건수는 대략임을 밝히게 함).

### 문의·조치 기록 문서 (비정형 업무 기록)

"한 묶음 = 문의 1건 + 조치" 형태의 기록 모음은 1500자로 자르면 무관한 기록 수십 건이 한 청크에 섞여
검색이 흐려진다. 배치가 기록 경계를 찾아 **기록 1건 = 청크 1개**로 나누고 날짜·지점·문의자·분류를 메타데이터로 저장한다
(`shared/records.py`).

| 형태 | 처리 |
| --- | --- |
| CSV | 1행 = 기록 1건, `헤더: 값` 줄로 저장. 헤더 이름으로 날짜(날짜/일자/접수일…), 문의자(문의자/요청자/지점/부서…), 분류(대분류/중분류/유형…), 문의, 조치 열을 자동 인식 |
| txt/md | 빈 줄(또는 `---`)로 나뉜 묶음 = 기록 1건. `12/29`, `12월 29일(월)`, `2024.12.29`, `## 12/29` 같은 **날짜만 있는 줄은 아래 기록들의 날짜**가 됨 |
| 빈 줄 없이 이어 쓴 기록 | `OO지점 OOO과장` 같은 문의자 줄, 날짜로 시작하는 줄, 조치 뒤에 다시 나온 `문의:` 라벨에서 새 기록으로 나눔 |
| 일반 문서(규정·매뉴얼) | 기록 신호(날짜/문의자/문의·조치 라벨)가 거의 없으면 기존 문단 청킹 그대로 |

- 질문에 날짜나 지점이 있으면("12/29 강남지점 문의", "12월 역삼지점 OTP") 그 조건에 맞는 기록을 우선 찾는다.
- 기록마다 내용 해시를 ID로 써서, 매일 덧붙는 기록 파일도 **새 기록만 임베딩**한다.
- 기록 문서는 LLM 엔티티 추출(지식 그래프)을 하지 않는다(기록마다 LLM 호출이 필요해 비용이 큼).
  유사 사례는 기록 단위 벡터·키워드 검색으로 묶인다. 필요하면 `NH_RAG_RECORD_ENTITY_EXTRACTION=1`.
- 출처 카드에는 근거로 쓰인 기록 수(`관련 N건`)와 대표 기록 발췌가 표시되고, 원문 보기에서 해당 기록이 강조된다.
- 청킹/키워드 규칙이 바뀐 버전으로 업데이트하면 **다음 배치가 자동으로** 모든 문서를 다시 나누고 키워드 색인을 다시 만든다
  (`--full` 불필요. 일반 문서는 재임베딩, 기록 문서는 바뀐 기록만 재임베딩).

### 임베딩 흐름 (Batch Pipeline)

```
documents/ 스캔 ── 미지원 형식/잠금 파일 → 경고 후 건너뜀
    │
    ├──→ SHA-256 해시 비교 (SQLite) ──→ 변경 없음: SKIP (error 문서는 재시도)
    │
    ├──→ 1단계 (CPU): 파싱 → 청킹(페이지 추적) → 임베딩 → ChromaDB 저장 → 형태소 토큰화
    │         └─ 청크별 LLM 엔티티 추출을 스레드풀에 제출 (동시 호출, 1단계와 병행)
    ├──→ 2단계: 문서별 [키워드 토큰 + 지식 그래프 + 메타]를 SQLite 트랜잭션 1개로 저장
    │
    └──→ 삭제된 문서 ──→ ChromaDB + SQLite(메타/토큰/그래프) 정리
```

## 설치 및 실행 (개발 PC)

```bash
pip install -r requirements.txt        # 서버/배치 실행용 (내부망 서버는 이것만)
pip install -r requirements-dev.txt    # 개발 PC: 테스트 도구 포함
```

> 개발 PC에서는 venv를 써도 되고(`python -m venv venv`), 내부망 서버처럼 시스템 Python에 바로 설치해도 됨.

### 환경변수 (.env)

`.env` 파일을 프로젝트 루트에 생성:

```env
NH_RAG_OPENAI_API_BASE=<OpenAI 호환 API 엔드포인트>
NH_RAG_OPENAI_API_KEY=<API 키>
NH_RAG_CHAT_MODEL=<채팅 모델명>

NH_RAG_EMBEDDING_BACKEND=local
NH_RAG_EMBEDDING_MODEL_PATH=./models/kure-v1

# 내부망: 모델 다운로드 시도를 막아 시작 지연을 없앰
HF_HUB_OFFLINE=1
TRANSFORMERS_OFFLINE=1

# 관련도 하한: 이보다 먼 청크는 컨텍스트에서 제외 (KURE-v1 시작값, 평가셋으로 조정)
NH_RAG_MAX_DISTANCE=0.65
# 가장 가까운 청크보다 0.25 이상 먼 청크도 제외 (덜 관련된 문서가 출처에 섞이는 것 방지)
NH_RAG_DISTANCE_MARGIN=0.25
```

> `NH_RAG_MAX_DISTANCE`는 임베딩 모델마다 적정값이 다르다. KURE-v1 측정에서 정답 청크는 0.24~0.56,
> 무관한 청크는 0.57~0.76이었다. 모델을 바꾸면 비워 두고 평가셋으로 다시 정할 것.

주요 선택 환경변수:

| 변수 | 기본값 | 설명 |
| --- | --- | --- |
| `NH_RAG_DOCUMENTS_DIR` | `./documents` | 임베딩 대상 문서 경로 |
| `NH_RAG_DATA_DIR` | `./data` | 데이터 저장 경로 (**로컬 디스크**에 둘 것, 네트워크 드라이브 금지) |
| `NH_RAG_LOG_DIR` | `./logs` | 로그 경로 |
| `NH_RAG_EMBEDDING_BACKEND` | `local` | `local`(sentence-transformers) 또는 `fastembed` |
| `NH_RAG_EMBED_THREADS` | `0` | 임베딩 CPU 스레드 수 (0=자동). 배치와 서버가 같은 PC면 배치 쪽을 절반으로 |
| `NH_RAG_CHUNK_SIZE` / `NH_RAG_CHUNK_OVERLAP` | `1500` / `150` | 청크 크기/오버랩 (문자 수) |
| `NH_RAG_VECTOR_TOP_K` | `5` | 최종 컨텍스트 최소 청크 수 (일반 문서 기준) |
| `NH_RAG_CANDIDATES` | `30` | Vector/BM25 각각의 RRF 후보 수 |
| `NH_RAG_CONTEXT_CHAR_BUDGET` / `NH_RAG_CONTEXT_MAX_CHUNKS` | `8000` / `30` | 짧은 기록 청크를 컨텍스트에 넣는 문자 예산 / 최대 건수 (LLM 컨텍스트가 작으면 줄일 것) |
| `NH_RAG_FILTER_MARGIN` | `0.1` | 날짜/지점 조건 검색에서 최근접 기록 거리 + 이 값 이내만 사용 (같은 지점의 다른 업무 기록 제외) |
| `NH_RAG_RECORD_ENTITY_EXTRACTION` | `0` | 기록 문서도 LLM 엔티티 추출을 할지 |
| `NH_RAG_SYNONYMS` | `./models/synonyms.txt` | 관리자 동의어 사전 |
| `NH_RAG_TERM_DISCOVERY` | `1` | 배치에서 동의어 그룹 자동 발견 |
| `NH_RAG_TERM_VERIFY_MAX` | `300` | 실행당 LLM 판정 후보 쌍 상한 (나머지는 다음 실행) |
| `NH_RAG_TERM_CONTEXT_MIN_SIM` | `0.5` | 문맥 유사 후보 기준 (용어 고유 문맥 벡터 코사인 유사도) |
| `NH_RAG_TERM_MAX_GROUP_SIZE` | `8` | 동의어 그룹 최대 크기 |
| `NH_RAG_TERM_QUERY_VARIANTS` | `2` | 용어를 다른 이름으로 바꿔 추가로 실행할 벡터 검색 수 |
| `NH_RAG_GRAPH_TOP_K` | `5` | 엔티티당 관계 수 |
| `NH_RAG_MAX_DISTANCE` | (없음) | 코사인 거리 상한 (KURE-v1 권장 시작값 0.65). 넘는 청크는 제외, 모두 넘으면 "관련 문서 없음" |
| `NH_RAG_DISTANCE_MARGIN` | (없음) | 최근접 청크 거리 + 이 값보다 먼 Vector 청크 제외 (권장 0.25) |
| `NH_RAG_BM25_MIN_RATIO` | `0.2` | BM25 1위 점수 대비 이 비율 미만 결과 제외 (흔한 단어 하나만 겹친 문서 제거) |
| `NH_RAG_GRAPH_PARTIAL_MIN_LEN` | `3` | 그래프 키워드 부분 일치 최소 길이 (2자 단어는 정확히 일치할 때만) |
| `NH_RAG_QUERY_KEYWORDS` | `kiwi` | 그래프 검색 키워드 추출: `kiwi`(LLM 호출 없음) / `llm` / `simple` |
| `NH_RAG_ENABLE_VECTOR` / `_BM25` / `_GRAPH` | `1` | 검색기 on/off |
| `NH_RAG_REWRITE_MODE` | `auto` | 멀티턴 질의 재작성: `auto`(지시어·생략 표현이 있거나 짧은 질문만 LLM 호출) / `always` / `never` |
| `NH_RAG_LLM_AUX_TIMEOUT` | `15` | 질의 재작성/키워드 LLM 호출 타임아웃(초) |
| `NH_RAG_LLM_STREAM_TIMEOUT` | `60` | 스트리밍 청크 간 최대 대기(초) |
| `NH_RAG_GEN_TEMPERATURE` | `0.2` | 답변 생성 temperature |
| `NH_RAG_GEN_MAX_TOKENS` | `0` | 답변 최대 토큰 (0=서버 기본값) |
| `NH_RAG_HISTORY_CHAR_BUDGET` | `12000` | 프롬프트에 넣는 대화 이력 최대 문자 수 |
| `NH_RAG_SESSION_TTL` | `3600` | 세션 만료(초, 마지막 사용 기준) |
| `NH_RAG_ENTITY_MAX_CHUNKS` | `50` | 문서당 엔티티 추출 청크 상한 (0=무제한) |
| `NH_RAG_LLM_CONCURRENCY` | `4` | 배치 엔티티 추출 동시 호출 수 (LLM 서버가 작으면 2) |
| `NH_RAG_PORT` | `8080` | 서버 포트 |
| `NH_RAG_CORS_ORIGINS` | (없음) | 다른 출처에서 API를 호출해야 할 때만 쉼표로 지정 |
| `NH_RAG_USER_DICT` | `./models/user_dict.txt` | Kiwi 사용자 사전 (`단어<TAB>NNP` 형식, 사내 용어/약어 등록) |

### 문서 임베딩

`documents/`에 문서를 배치한 후:

```bash
python -m batch.batch           # 증분 임베딩 (변경된 문서만)
python -m batch.batch --full    # 전체 재임베딩 (임베딩 모델 변경 시 필수)
python -m batch.batch --status  # 문서 상태, 실패 사유, 최근 실행 이력
python -m batch.batch --terms   # 사내 용어 동의어 그룹 확인
```

- DRM/암호/배포용 문서, 스캔 이미지 PDF는 "복호화 후 다시 배치" 안내와 함께 건너뜀 (`--status`에서 확인)
- 임베딩 모델을 바꾸면 증분 실행은 중단되고 `--full`을 요구함 (벡터 차원이 섞이는 사고 방지)
- LLM 호출 한도 초과 등으로 엔티티 추출이 일부 실패한 문서는 `partial`로 기록되어 검색은 바로 되고, 지식 그래프는 다음 실행에서 자동으로 다시 시도함. 서버가 수 분 이상 기다리라고 하면(일일 할당량 소진) 기다리지 않고 건너뜀

### 서버 실행

```bash
python -m backend.app
```

브라우저에서 `http://<서버IP>:8080` 접속. 워커는 1개로 실행됨(세션/색인이 프로세스 메모리에 있음).

## 화면 구성

- 질문을 제목으로, 그 아래 **출처 카드**(번호·파일명·페이지·발췌)와 답변을 보여준다. 답변 속 `[문서 n]`은 인용 칩으로 바뀌어 누르면 원문 패널이 열린다.
- 밝은 테마가 기본이며 오른쪽 위 버튼으로 다크 테마로 바꿀 수 있다 (브라우저에 기억됨).
- 글꼴(Pretendard)과 아이콘(Lucide)은 `frontend/` 안의 파일이라 내부망에서 그대로 동작한다.
- **브랜드 색 변경**: `frontend/css/base.css`의 `--brand`, `--brand-hover`, `--brand-soft`, `--brand-border`를 라이트(`:root`)와 다크(`[data-theme="dark"]`) 각각 수정한다.

## 내부망 반입 및 운영 (Windows, 시스템 Python, GPU 없음)

### 1. 외부망 PC에서 반입물 준비

내부망 서버와 **같은 Python 버전(3.11 또는 3.12, 64bit)** 을 쓰는 Windows PC에서:

```bat
REM (1) 패키지 wheel 수집 (torch는 CPU 전용 휠을 먼저 받음)
pip download torch==2.2.2 --index-url https://download.pytorch.org/whl/cpu -d wheels
pip download -r requirements.txt -d wheels
REM kiwipiepy_model은 소스 배포본(약 80MB)이라 wheel로 미리 빌드
pip wheel kiwipiepy_model==0.25.0 --no-deps -w wheels

REM (2) 임베딩 모델 저장 (약 2.3GB)
python -c "from sentence_transformers import SentenceTransformer as S; S('nlpai-lab/KURE-v1').save('models/kure-v1')"
```

반입 목록: 소스 코드, `wheels/`, `models/kure-v1/`, (선택) `models/user_dict.txt`

### 2. 내부망 서버에 설치 (venv 없이 시스템 Python)

```bat
python --version    :: 3.11.x 또는 3.12.x (64bit) 여야 함. 3.13 이상은 torch 2.2.2 미지원
pip install --no-index --find-links wheels -r requirements.txt
```

`.env`에 LLM 접속 정보(`NH_RAG_OPENAI_API_BASE`, `NH_RAG_OPENAI_API_KEY`, `NH_RAG_CHAT_MODEL`)와
`NH_RAG_EMBEDDING_MODEL_PATH=./models/kure-v1`을 설정한다.
- `.env`의 상대 경로는 실행 위치와 관계없이 **프로젝트 폴더 기준**으로 해석된다.
- 로컬 모델 폴더를 쓰면 HuggingFace 오프라인 모드와 ChromaDB 사용 통계 끄기가 자동 적용된다(외부 접속 시도 없음).
- 사내 LLM이 추론형 모델(GLM 등)이라 응답 앞에 `<think>…</think>`가 붙어도, 답변 화면에는 추론 부분을 보내지 않고
  JSON 응답(동의어 판정·엔티티 추출·질의 재작성)도 추론 부분을 걷어낸 뒤 읽는다.

설치가 끝나면 **설치 점검**을 실행한다. Python 버전, 패키지, `.env`, 모델 로드, 형태소 분석기, 폴더 권한,
검색 데이터, LLM 서버 연결, 포트를 한 번에 확인하고 실패 항목과 조치 방법을 보여준다.

```bat
python -m scripts.check_install          :: 전체 점검 (1~2분)
python -m scripts.check_install --quick  :: 모델 로드/LLM 호출 생략
```

### 3. 기존 버전에서 전환 (최초 1회)

1. `data/` 폴더를 통째로 백업
2. 서버 중지 → `python -m batch.batch --full` (업무 외 시간 권장, 모델·키워드 색인·그래프를 한 번에 재구축)
   - KURE-v1은 CPU에서 1500자 청크 1개 임베딩에 약 1초(Apple M1 네이티브 기준 측정)가 걸리므로,
     청크 1,000개(문서 100건 안팎)면 15~20분 정도 예상. 이후 증분 실행은 바뀐 문서만 처리
3. 서버 시작, `python -m scripts.eval_retrieval`로 검색 품질 확인
4. 이전 KùzuDB 파일(`data/kuzudb`, `data/kuzudb.wal`)은 더 이상 쓰지 않으므로 삭제
5. 롤백이 필요하면 `.env`를 되돌리고 백업한 `data/`를 복원

### 4. 서버 자동 시작

수동 실행은 프로젝트 폴더의 `run_server.bat`을 더블클릭한다(창을 닫으면 서버 종료).

자동 시작은 작업 스케줄러에 "시스템 시작 시" 트리거로 `run_server.bat --scheduled`를 등록한다.
- "사용자의 로그온 여부에 관계없이 실행"을 선택하고, 시스템 환경변수 `NH_RAG_PYTHON`에 python.exe 전체 경로를 지정하는 것을 권장
- 콘솔 출력은 `logs\server_console.log`, 상세 로그는 `logs\server.log`(날짜별 회전)에 남음
- 다른 PC에서 접속하려면 Windows 방화벽에서 서버 포트(기본 8080) 인바운드를 허용

### 5. 배치 스케줄 등록

작업 스케줄러에 `batch\run_embedding.bat --scheduled`를 등록 (야간 권장).

- 스케줄러 계정의 PATH가 다를 수 있으므로 **시스템 환경변수 `NH_RAG_PYTHON`에 python.exe 전체 경로를 지정**하는 것을 권장
  (선택 순서: `NH_RAG_PYTHON` → `venv\Scripts\python.exe` → PATH의 `python` → `py -3`)
- `--scheduled`면 `pause` 없이 `logs\batch_scheduled.log`에 기록하고 종료 코드(0 성공 / 1 일부 실패 / 2 중단)를 반환
- 더블클릭 실행은 결과 화면을 보여주고 키 입력을 기다림
- 서버가 켜져 있어도 실행 가능(`--full` 포함). 배치가 끝나면 서버가 30초 안에 새 데이터를 자동 반영
- 배치는 동시에 하나만 실행됨(`data/batch.lock`). 이미 실행 중이면 새 실행은 종료 코드 2로 바로 끝남
- 배치는 CPU를 많이 쓰므로 서버와 같은 PC라면 `NH_RAG_EMBED_THREADS`를 코어 수의 절반으로 제한

### 접근 범위 주의

로그인/권한 기능이 없으므로 **`documents/`에 넣은 문서는 서버에 접속하는 모든 사용자가 검색·열람할 수 있음**. 공개 범위가 제한된 문서는 넣지 말 것.

## API

| Method | Endpoint | 설명 |
| --- | --- | --- |
| `POST` | `/api/chat` | 채팅 메시지 전송 (SSE 스트리밍 응답) |
| `POST` | `/api/chat/new` | 새 세션 생성 |
| `GET` | `/api/chat/history?session_id=` | 대화 이력 조회 (메시지 id, 출처, 피드백 포함) |
| `POST` | `/api/feedback` | 답변 피드백 `{session_id, message_id, rating: up/down, comment?}` |
| `GET` | `/api/documents/text?doc_id=` | 출처 원문 텍스트 (등록된 문서만) |
| `GET` | `/api/status` | 첫 화면 안내용 `{documents, last_updated, notice}` (검색 가능 문서 수, 마지막 갱신, 검색 제한 경고) |
| `GET` | `/` | 프론트엔드 정적 파일 |

### POST /api/chat

```json
{ "message": "사내 규정에 대해 알려줘", "session_id": "..." }
```

입력 검증 실패(빈 메시지, 2000자 초과)는 `400`. SSE 이벤트 순서: `session → no_results? → sources? → token* → done | error`

| 이벤트 | 데이터 | 설명 |
| --- | --- | --- |
| `session` | `{"session_id": "..."}` | 세션 ID (검색 완료 직후) |
| `no_results` | 빈 문자열 | 관련 문서 없음 |
| `sources` | `[{"index", "file_name", "excerpt", "doc_id", "page"}]` | 참조 문서 출처 (생성 전에 전송) |
| `token` | 텍스트 조각 | 응답 토큰 (반복) |
| `done` | `{"message_id": n}` 또는 빈 문자열 | 응답 완료 (피드백 대상 id) |
| `error` | 에러 메시지 | 오류 발생 |

## 검색 품질 평가

```bash
python -m scripts.build_eval_set --n 200              # 사내 LLM이 청크마다 사용자 말투 질문 생성 → tests/eval/qa_auto.jsonl
python -m scripts.eval_retrieval --file tests/eval/qa_auto.jsonl --verbose
python -m scripts.eval_retrieval --verbose            # 직접 작성한 tests/eval/qa.jsonl
python -m scripts.eval_retrieval --disable graph      # 검색기별 기여도
python -m scripts.export_feedback --rating down --as-eval --out tests/eval/qa_feedback.jsonl   # 👎 사례
```

- **자동 평가셋**: 임베딩된 청크를 문서별로 고르게 뽑아, 사내 LLM이 "이 청크로 답할 수 있는 실제 직원 말투의 질문"을 만든다.
  정답은 그 청크 자체라서 **청크 단위 적중**(정답 청크가 컨텍스트 상위 10개 안에 들어갔는지)과 청크 MRR로 채점한다.
  기록 문서는 수백 건이 한 파일에 있어 파일 단위 적중(hit@k)만으로는 의미가 없다.
- 반입 후 먼저 자동 평가셋으로 기준치를 재고, `NH_RAG_MAX_DISTANCE`·`NH_RAG_DISTANCE_MARGIN`·`NH_RAG_FILTER_MARGIN`·
  `NH_RAG_CONTEXT_MAX_CHUNKS` 등을 바꿀 때마다 비교한다. (가상 데이터로 정한 값이므로 사내 데이터로 다시 맞출 것)

## 테스트

```bash
pytest                                                    # 단위 테스트
python scripts/ui_smoke_test.py http://localhost:8080     # 화면 시나리오 (서버 실행 중, Chrome 필요)
```

테스트는 `tests/conftest.py`가 임시 디렉토리와 더미 LLM 설정을 강제하므로 실제 `data/`와 `.env`를 건드리지 않음.
