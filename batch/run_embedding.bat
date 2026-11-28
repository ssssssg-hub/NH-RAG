@echo off
REM ============================================================
REM NH-RAG 문서 임베딩 배치 실행
REM
REM  더블클릭/수동 실행 : run_embedding.bat [--full]
REM                      → 실행 결과를 화면에 보여주고 키 입력을 기다립니다.
REM  작업 스케줄러 등록 : run_embedding.bat --scheduled
REM                      → pause 없이 logs\batch_scheduled.log 에 기록하고 종료 코드를 반환합니다.
REM
REM  Python 실행 파일 선택 순서 (venv 없이 시스템 Python 사용 가능)
REM    1) 환경변수 NH_RAG_PYTHON  (예: C:\Python311\python.exe)  ← 스케줄러 사용 시 권장
REM    2) 프로젝트의 venv\Scripts\python.exe (있는 경우)
REM    3) PATH의 python
REM    4) py -3 (Python 런처)
REM
REM  종료 코드: 0 성공, 1 일부 문서 실패, 2 실행 중단, 9 Python 없음
REM ============================================================
setlocal
chcp 65001 >nul
cd /d "%~dp0\.."
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"

set "PY="
if defined NH_RAG_PYTHON set "PY="%NH_RAG_PYTHON%""
if not defined PY if exist "venv\Scripts\python.exe" set "PY="venv\Scripts\python.exe""
if not defined PY (
    where python >nul 2>nul && set "PY=python"
)
if not defined PY (
    where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
    echo [ERROR] Python을 찾을 수 없습니다. NH_RAG_PYTHON 환경변수에 python.exe 경로를 지정하세요.
    exit /b 9
)

set "SCHEDULED="
set "ARGS="
:parse_args
if "%~1"=="" goto run
if /i "%~1"=="--scheduled" (
    set "SCHEDULED=1"
) else (
    set "ARGS=%ARGS% %1"
)
shift
goto parse_args

:run
if defined SCHEDULED goto run_scheduled

%PY% -m batch.batch %ARGS%
set "CODE=%ERRORLEVEL%"
echo.
echo 종료 코드: %CODE%
pause
exit /b %CODE%

:run_scheduled
if not exist logs mkdir logs
echo ==== %DATE% %TIME% 배치 시작 (args:%ARGS%) ==== >> "logs\batch_scheduled.log"
%PY% -m batch.batch %ARGS% >> "logs\batch_scheduled.log" 2>&1
set "CODE=%ERRORLEVEL%"
echo ==== %DATE% %TIME% 배치 종료 (code=%CODE%) ==== >> "logs\batch_scheduled.log"
exit /b %CODE%
