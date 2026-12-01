@echo off
@rem Windows CMD wrapper for scripts/repro.ps1 (PowerShell execution policy may block .ps1)
setlocal
set "REPO=%~dp0.."
set "PYTHONPATH=%REPO%\src;%REPO%\.pylibs"
set "PY=%REPO%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

pushd "%REPO%"
"%PY%" -m ragbot.ingest.build || goto :err
"%PY%" -m ragbot.index.bm25 || goto :err
"%PY%" -m ragbot.eval.retrieval || goto :err
"%PY%" -m ragbot.eval.ablation || goto :err
popd
echo reports written to data\eval\reports\
exit /b 0

:err
echo repro failed
popd
exit /b 1
