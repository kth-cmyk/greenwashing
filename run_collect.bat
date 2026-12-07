@echo off
setlocal
cd /d "%~dp0"
if not exist "logs" mkdir "logs"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "LOG=logs\run_collect.log"
echo [%DATE% %TIME%] start>>"%LOG%"
".\python\python.exe" -X utf8 collect.py --inbox --apply>>"%LOG%" 2>&1
".\python\python.exe" -X utf8 collect.py --source mat --api --apply>>"%LOG%" 2>&1
".\python\python.exe" -X utf8 collect.py --source energy --apply>>"%LOG%" 2>&1
".\python\python.exe" -X utf8 crawl_hb.py --force>>"%LOG%" 2>&1
if errorlevel 1 (
  echo [%DATE% %TIME%] kaca crawl failed>>"%LOG%"
) else (
  ".\python\python.exe" -X utf8 collect.py --source kaca --apply>>"%LOG%" 2>&1
)
".\python\python.exe" -X utf8 backfill_history.py --source all --apply>>"%LOG%" 2>&1
echo [%DATE% %TIME%] done>>"%LOG%"
endlocal
