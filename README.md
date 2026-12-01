# ragbot — 智家5G产品知识 Agentic RAG

> 把一张 2.8MB 的运营商内部产品知识页，变成可检索、可计算、可评测、可追溯的 Agentic RAG 服务。

状态：**M1 完成，M2 进行中**（结构化知识库 + BM25 检索 + 检索评测已跑通；dense/rerank/生成待 API Key）。本仓库从 Dify 低代码原型演进而来，Dify 版本保留为基线。进度与指标见 [`docs/checkpoint1.md`](docs/checkpoint1.md)。

## 当前结果（可复现）

- 结构化知识库：48 产品 / 5 促销 / 25 规则 / 158 chunks，构建校验 0 错误。
- 黄金集：35 题（32 题含可核验证据 target，3 题拒答）。
- 检索（top-10）：Hit@10 **100%**、Recall@10 **86.9%**、MRR **0.772**；对照 BM25 基线为 93.8% / 81.1% / 0.684。
- 13 个单测通过（解析、入库、查询扩展、意图加权、检索）。

## 为什么做

- 产品参数是强结构数据（档位/流量/宽带/调测费/券分期/生效期），纯向量检索容易混淆同价不同款；
- 业务问题包含大量确定性计算（首月折算、违约金、券分摊）和时间条件（上线/下线/区域），必须交给工具与结构化数据；
- 没有评测就无法证明"优化有效"，因此本项目第一步是评测集与基线，而不是调参。

## 目标架构（WIP）

```
原始 HTML → 结构化产品库 + 规则库 + 分块语料 → 混合检索（BM25 + bge-m3 + reranker）
                                                   ↓
用户问题 → 护栏/改写 → v2 固定管线 / v3 Agent Loop（工具调用） → 生成+引用 → 校验 → 回答
                                                   ↓
                                      SQLite trace / 评测报告 / UI 回放
```

## 快速开始

Windows（当前环境；依赖装在 `.pylibs`，因为沙箱下 pip 的临时文件被拒）：

```powershell
$repo = "<仓库绝对路径>"
$env:PYTHONPATH = "$repo\src;$repo\.pylibs"
$py = "$repo\.venv\Scripts\python.exe"

& $py -m ragbot.ingest.build --out "$repo\data\derived"
& $py -m ragbot.index.bm25
& $py -m ragbot.eval.retrieval
& $py -m ragbot.eval.ablation
& $py -m pytest -q -p no:cacheprovider "$repo\tests"
```

标准环境（有完整 pip 时）：

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"
cp .env.example .env   # 填入 API Key
python -m ragbot.ingest.build
python -m ragbot.index.bm25
python -m ragbot.eval.retrieval
```

## 目录

| 目录 | 内容 |
|---|---|
| `src/ragbot/ingest` | HTML 表格/章节解析、产品与规则结构化、分块 |
| `src/ragbot/index` | BM25 + 向量索引构建 |
| `src/ragbot/retrieve` | 混合检索、重排、查询拆分 |
| `src/ragbot/tools` | 结构化查询与确定性计算工具 |
| `src/ragbot/pipeline` | v2 固定管线、引用与校验 |
| `src/ragbot/agent` | v3 Agent 循环 |
| `src/ragbot/eval` | 评测集、指标、Judge、报告 |
| `src/ragbot/serve` | FastAPI + 静态 UI |
| `docs/` | 架构、ADR、benchmark、demo 脚本 |

## 数据说明

`data/raw/`、`data/corpus/`、`data/eval/` 含内部资料，已被 `.gitignore` 排除；公开版本需使用脱敏/匿名化语料。详见 `docs/data-card.md`。
