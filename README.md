# FrontierBrief Cloud Pricing Agent

面向开发者与企业的**大模型 API 定价与合规选型 Agentic RAG**（公开版在线演示：`https://pricing.frontierbrief.app`）。

## 核心特性
- **模型库与规则库**：覆盖 **16 家全球原厂与聚合平台、118 款主流模型**（含 8 家国内原厂境内备案人民币直供价格：百炼、混元 `Hy4.1 flash`、智谱 `GLM-5.4`/`5.3-Flash`、火山豆包、阶跃 `Step-5`、MiniMax `M4`/`M3`、百度 `ERNIE-5.5-Flash` 与 DeepSeek `V4.1-Flash-1214`，以及 Google `Gemini 4` 全系）与 **8 条核心计费/合规硬规则**。
- **确定性工具防幻觉（Zero-Hallucination Math）**：所有算费、调价生效日、缓存写入/存储费、阶梯全量跳档、合规/并发筛选与多模型比价排序全部交由纯 Python 工具执行（`src/ragbot/corpora/cloud_pricing/tools/pricing_tools.py`）：
  - `estimate_monthly_api_cost`：月度账单测算（动态 UTC 日期锚点）、跨年定时调价（如 Gemini 3.8 Flash `2027-01-01` 翻倍）、5m/1h 显式缓存写入费、小时存储费、阶梯全量跳档与 Batch/缓存互斥拦截。
  - `check_model_eligibility`：中国大陆备案合规、上下文窗口、公开并发上限核验及 Batch vs 实时 SLA 冲突检查。
  - `compare_models_cost`：多模型统一币种批量算费、自动合规过滤与确定性升序排序比价。
- **拒答护栏**：对未收录/未发布型号或私有化部署报价（如 `Claude 4.5 Sonnet` 企业私有化报价、`GPT-7 Ultra`）、未披露并发配额及违规请求零编造直接拒答。
- **生产防护、真流式与热重载**：Gemini AI Studio 主通道 + DeepSeek 自动容灾、**Token 级真流式 SSE**（`/api/ask/stream`，兼容并行 `tool_calls` 与非 SSE 自动回退）、按 `mtime/size` 免重启热重载 `models.json` / `pricing_rules.json` / BM25 索引、Cloudflare Turnstile、反代真实 IP 防伪造滑动窗口限流（含 `/api/feedback` 单 IP 限流）、全站日预算硬熔断、SQLite Trace/反馈持久化与零外链字体秒开前端。
- **定时定价采集与 Webhook 告警**：内置 **18 处全球原厂官方定价源（支持 `.md` 纯 Markdown / HTML 直链）+ 4 家聚合平台（共 22 个源）** 快照抓取、Unified Diff、原厂品牌前缀防串标过滤、跨币种汇率归一 `>5×` 异常熔断与 **`zero_models_alert` 原厂 0 产出强告警**，支持 Grok Bot HTTP Webhook（Bearer / HMAC-SHA256）与可选 SMTP 兜底。

## 黄金评测集（23 题）与历史 19×3 在线对比评测

基于 `gemini:gemini-helium`（`temperature=0.0`）的历史 19×3 基线结果：

| 评测组 | 总体准确率 (19题) | 业务题准确率 (15题) | 幻觉率 | 拒答准确率 (4题) | 工具轨迹命中率 |
|---|---:|---:|---:|---:|---:|
| Baseline A（纯 LLM 直出） | 8/19 (42.1%) | 6/15 (40.0%) | 6/19 (31.6%) | 2/4 (50.0%) | N/A |
| Baseline B（基础 RAG 无工具） | 16/19 (84.2%) | 13/15 (86.7%) | 3/19 (15.8%) | 3/4 (75.0%) | N/A |
| **完整版 C（Agentic RAG + 3 工具 + 护栏）** | **19/19 (100.0%)** | **15/15 (100.0%)** | **0/19 (0.0%)** | **4/4 (100.0%)** | **19/19 (100.0%)** |

现黄金评测集已扩至 **23 题**（新增 `PUB-20 ~ PUB-23`，覆盖已收录 Anthropic 计费防误拒、百炼国内版 `context_tiers` 全量跳档、智谱/豆包/MiniMax 中文别名合规核查与 2027 跨年调价），`PUB-18` Rubric 已改为从真实 `models.json` 动态计算实时排行真值。完整历史 19×3 逐题报告见 `data/public/cloud_pricing/eval/reports/cloud_pricing_ablation.md`。

## 快速开始（本地运行与测试）

```bash
cp .env.example .env  # 填入 GEMINI_API_KEY 或 DEEPSEEK_API_KEY
pip install -e ".[dev]"
pytest -v

# 启动本地 Web Demo
uvicorn ragbot.corpora.cloud_pricing.serve.app:app --reload --port 8000
```

## GCP 生产部署与 GitHub Actions 自动部署
见 `deploy/DEPLOY_GCP.md`（Docker Compose + Caddy 自动 HTTPS 与 SSE 无缓冲反代 + `systemd` timer 每日采集 + `.github/workflows/deploy.yml` 推送 `main` 自动 SSH 部署 / 手动 `workflow_dispatch` 一键触发）。

## License
MIT License — 详见 `LICENSE`。
