@echo off
REM ============================================================
REM NH-RAG 서버 실행
REM
REM  더블클릭/수동 실행 : run_server.bat
REM                      → 콘솔 창에 로그를 보여줍니다. 창을 닫으면 서버가 종료됩니다.
REM  작업 스케줄러 등록 : run_server.bat --scheduled   ("시스템 시작 시" 트리거 권장)
REM                      → 콘솔 출력을 logs\server_console.log 에 기록합니다.
REM                        (상세 로그는 항상 logs\server.log 에 날짜별로 남습니다)
REM
REM  Python 실행 파일 선택 순서는 batch\run_embedding.bat 과 같습니다.
REM    1) 환경변수 NH_RAG_PYTHON  2) venv\Scripts\python.exe  3) PATH의 python  4) py -3
REM ============================================================
setlocal
chcp 65001 >nul
cd /d "%~dp0"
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

if /i "%~1"=="--scheduled" goto run_scheduled

%PY% -m backend.app
set "CODE=%ERRORLEVEL%"
echo.
echo 서버가 종료되었습니다. (종료 코드: %CODE%)
pause
exit /b %CODE%

:run_scheduled
if not exist logs mkdir logs
echo ==== %DATE% %TIME% 서버 시작 ==== >> "logs\server_console.log"
%PY% -m backend.app >> "logs\server_console.log" 2>&1
set "CODE=%ERRORLEVEL%"
echo ==== %DATE% %TIME% 서버 종료 (code=%CODE%) ==== >> "logs\server_console.log"
exit /b %CODE%
