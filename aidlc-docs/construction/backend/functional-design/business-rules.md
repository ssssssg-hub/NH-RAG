# Backend Unit - Business Rules

## BR-B01: 세션 관리
- session_id가 없거나 유효하지 않으면 자동으로 신규 세션 생성
- 세션은 서버의 SQLite(`data/nh_rag_chat.db`)에 저장되어 서버 재시작 후에도 유지된다 (마지막 사용 후 1시간 미사용 시 만료)
- 세션당 대화 이력은 최근 20턴으로 제한 (오래된 것부터 제거)
- 프롬프트에는 20턴 중 문자 예산(`NH_RAG_HISTORY_CHAR_BUDGET`) 안에 드는 최신 이력만 포함한다
- 응답이 실패/중단되어 답변이 전혀 없으면 해당 질문은 이력에서 롤백한다 (재시도 시 중복 방지). 부분 답변은 저장한다
- 같은 세션의 요청은 순서대로 처리한다

## BR-B02: 입력 검증
- message가 빈 문자열(공백만 포함 포함)이면 400 에러 반환
- message 최대 길이: 2000자 (초과 시 400)

## BR-B03: 하이브리드 검색
- Vector, BM25(한국어 형태소 키워드), Graph 검색을 병렬 수행
- Graph 검색 키워드는 기본적으로 형태소 분석(Kiwi)으로 추출한다 (설정으로 LLM 방식 선택 가능)
- 검색 결과가 없으면 context 없이 LLM에 질의하고 "관련 문서 없음"을 먼저 밝히는 일반 응답을 한다 (사내 고유 정보는 추측 금지)
- RRF(k=60)로 결과 결합. Graph가 찾은 문서의 청크가 후보에 없으면 그 문서에서 질의와 가장 가까운 청크를 보충한다
- 관련도 하한(`NH_RAG_MAX_DISTANCE`)을 설정하면 그보다 먼 Vector 결과는 제외한다
- 일부 검색기가 실패해도 나머지 결과로 진행한다 (Graceful Degradation)

## BR-B04: 프롬프트 구성
- system prompt(1개): RAG 역할 정의 + 출처 기반 답변 지시 + 참조 문서
- context: `[문서 n: 파일명 (p.페이지)]` 라벨이 붙은 검색 청크 + Graph 관계 정보
- history: 세션 내 이전 대화 (현재 질문 제외)
- user query: 현재 질문

## BR-B05: 스트리밍 응답
- SSE 이벤트 타입: session, no_results, sources, token, done, error
- 순서: session → no_results? → sources? → token* → done | error
- sources: 검색 직후, 토큰보다 먼저 출처 정보 JSON 전송
- done: 스트림 종료 신호. 저장된 답변의 message_id를 함께 전송 (피드백용)
- error: 에러 발생 시 에러 메시지 전송
- 클라이언트가 연결을 끊으면 LLM 스트림도 닫는다

## BR-B06: 출처 생성
- 검색 결과 청크의 file_name, doc_id, page, content를 출처로 사용
- 동일 문서(doc_id)의 여러 청크는 하나의 출처로 병합하고 1부터 번호(index)를 붙인다
- 원문 발췌는 200자로 제한
- 원문 보기(`GET /api/documents/text`)는 임베딩 완료 상태로 등록된 문서이며 문서 디렉토리 안의 파일만 허용한다

## BR-B07: 에러 처리
- LLM API 실패 시 SSE error 이벤트 전송
- 검색 실패 시 context 없이 LLM 호출 시도
- 전체 실패 시 "응답 생성에 실패했습니다. 다시 시도해주세요." 메시지
- LLM 보조 호출(질의 재작성/키워드) 15초, 스트림 청크 간 60초 타임아웃

## BR-B08: 피드백
- 답변(assistant 메시지)에 👍/👎와 선택 의견(1000자 이내)을 남길 수 있다. 같은 답변은 덮어쓴다
- 피드백은 질문/답변/출처 스냅샷과 함께 저장된다
