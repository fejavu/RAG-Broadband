#!/usr/bin/env pwsh
# 一键复现 M1：构建知识库 -> BM25 索引 -> 检索评测 -> 消融实验
# 用法：pwsh scripts/repro.ps1
param([string]$Repo = (Split-Path -Parent $PSScriptRoot))

$ErrorActionPreference = "Stop"
$env:PYTHONPATH = "$Repo\src;$Repo\.pylibs"

$py = Join-Path $Repo ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }

Push-Location $Repo
try {
    Write-Host "== 1/4 ingest: build products/rules/chunks =="
    & $py -m ragbot.ingest.build
    if ($LASTEXITCODE -ne 0) { throw "ingest failed" }

    Write-Host "== 2/4 index: build BM25 =="
    & $py -m ragbot.index.bm25
    if ($LASTEXITCODE -ne 0) { throw "index failed" }

    Write-Host "== 3/4 eval: BM25 retrieval on golden set =="
    & $py -m ragbot.eval.retrieval
    if ($LASTEXITCODE -ne 0) { throw "retrieval eval failed" }

    Write-Host "== 4/4 ablation: query expansion / intent boost / multi-query =="
    & $py -m ragbot.eval.ablation
    if ($LASTEXITCODE -ne 0) { throw "ablation failed" }
}
finally {
    Pop-Location
}

Write-Host "报告已写入 data/eval/reports/"
