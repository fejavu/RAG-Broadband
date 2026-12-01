# 学习与工程路线图（14 周：核心 8 周 + 进阶 6 周）

> 结对角色：资深工程师带练。**代码由我写并讲解；你读代码、预测输出、提问验证、写 ADR 与复盘。**
> 每次课 3 小时：原理 45 分钟 → 代码 90 分钟 → 评测与复盘 45 分钟。

## 总览

| 周期 | 阶段 | 学到什么 | 工程产出 | 验收指标 |
|---|---|---|---|---|
| W1–W2 | 0 地基 | 检索指标数学、端到端数据链路 | 可写工作树、`.env` 联通、CI、一键复现、数据卡 | CI 绿；`python -m` 全链路 exit 0 |
| W3–W4 | 1 稠密检索 | 双塔/对比学习直觉、bge-m3、余弦相似度 | `EmbeddingClient`（缓存）、`DenseRetriever` | dense vs BM25 强弱项对照 |
| W5–W6 | 1 融合与重排 | RRF 公式与扫参、cross-encoder | `HybridRetriever`、`Reranker`、消融矩阵 | MRR ≥ 0.85，Recall@5 ≥ 0.75，Hit@10 = 100% |
| W7–W8 | 2 查询与证据 | rewrite/拆分、上下文预算、Lost-in-the-Middle | `pipeline/` v2、证据包、去重融合 | 多跳子集召回提升 |
| W9–W10 | 3 生成与校验 | prompt、JSON schema、拒答、faithfulness、judge 偏差 | generate + verifier + 答案评测 | 支撑率 ≥ 90%，拒答 3/3 |
| W11–W12 | 4 Agent | function calling、ReAct vs plan-execute、trace | 5 工具 + 限步 loop + JSONL trace | 多步成功率表 |
| W13–W14 | 5 交付 | 系统设计表述 | FastAPI、Docker、ADR-001~004、benchmark | 可演示可投递 |

## 阶段 0 任务清单（当前执行）

- [x] 工作树重建为沙箱可写（旧内容备份于 `D:\Jiaxing\_ragbroadband_backup_20261201`）
- [x] 修复 `pyproject.toml` 入口：`ragbot-index → ragbot.index.bm25:main`、`ragbot-eval → ragbot.eval.retrieval:main`，新增 `ragbot-eval-ablation`
- [x] `.gitignore` 增加 `.gitpublish/`、`.githome/`、`.ssh/`、`.session-dump/`
- [x] CI（`.github/workflows/ci.yml`）、数据卡、ADR 模板、baseline 说明
- [x] 一键复现：`scripts/repro.cmd`（PowerShell 执行策略可能拦 `.ps1`）
- [ ] `.env` 写入 DeepSeek / SiliconFlow key（**你在做**）
- [ ] 连通性冒烟：一次 bge-m3 embedding + 一次 DeepSeek chat，记录耗时与费用
- [ ] 你写 ADR-000 数据契约，我批改

## 学习闭环

1. 课前：读 `docs/learn/sN.md` 的预习问题，写下你的答案。
2. 课中：我写代码并逐行讲；你随时打断提问；每段代码我先让你预测输出再运行。
3. 课后：小测 5 题 + 追踪任务 + 复盘 200 字（原以为/实际/没吃透的点）。
4. 每阶段末：你写 ADR（设计决策）与 benchmark 解读，我逐条批改。

## Python 底线补课（穿插进行，不单开课）

按当前仓库代码需要，随课讲解并练习：list/dict 与推导式、`sorted(key=)`、`pathlib`、`json`、
`argparse`、`pydantic`、`try/except`、`unittest/pytest` 的基本用法。每个语法点都在真实文件里指出一次用法。

## 风险与依赖

- **8 周只覆盖阶段 0–2（核心检索）**；阶段 3–5 再需约 6 周，进度以评测数字为准，不硬赶。
- 依赖你的 API 额度；`bge-m3` 对 158 个 chunk 的向量化成本可忽略，生成与 judge 是主要开销。
- 促销有有效期，知识库与金标集需随数据更新重跑；每次重跑记录日期。
