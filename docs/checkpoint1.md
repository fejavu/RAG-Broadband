# Checkpoint 1：数据工程与检索基线

日期：2026-11-30　状态：M1 完成，M2 进行中（BM25 检索 + 评测已跑通；dense/生成待 API Key）

## 1. 本轮交付

| 交付物 | 位置 | 说明 |
|---|---|---|
| 结构化产品库 | `data/derived/products.json` | 48 条，来自 6 张主产品表，逐条带 source（表序/行序） |
| 促销活动库 | `data/derived/promotions.json` | 5 条，含 Q10 关键证据 91428422（169 融合减 10 元/月×24 月） |
| 业务规则库 | `data/derived/rules.json` | 25 条，覆盖首月/计费/速率/权益/违约金/下线/促销规则 |
| 检索语料 | `data/derived/chunks.json` | 158 chunks：product 48 / summary 48 / promotion 5 / rule 25 / doc 32 |
| 数据校验 | 构建日志 | validation errors = 0 |
| BM25 索引 | `data/index/bm25.json` | jieba `cut_for_search` + BM25Okapi(k1=1.5, b=0.75) |
| 黄金评测集 | `data/eval/golden_core.json` | 35 题：基础 15 + 进阶 20；32 题有可核验 targets，3 题拒答 |
| 检索评测 | `src/ragbot/eval/retrieval.py` | Hit@K / Recall@K / MRR / 分类 / 未命中证据 |
| 检索消融 | `src/ragbot/eval/ablation.py` | 4 种配置对比，输出 `data/eval/reports/retrieval_ablation.md` |
| 单测 | `tests/` | 13 passed（解析/入库/检索） |

## 2. 数据质量

- 产品：48 条，系列分布 智家版 22 / 终端版 7 / 全享版 10 / 生态版 7 / 999万兆 1 / 599万兆 1，与源文档速查 48 条一致；产品 ID 无重复。
- 关键字段：语音/流量/宽带/副宽/安装调测费缺失均被校验拦截；宽带“上行1000M下行10000M”按下行解析（万兆=10000M）；调测费注释保留原文。
- 时间与区域：产品上线/下线、生态版 2026-05-27 区域下线、169 伴学 2026-11-19、全享版 2026-05-15 超清可选+200 均已结构化为规则/属性，供 as-of 查询使用。
- 已知边界：促销表中 91428422 属于活动而非产品，已从产品表排除；2026 融合 79/99/119/169/179/199 在 T22 中已入库。

## 3. 检索基线（32 题有 target 的黄金题，top-10）

| 配置 | Hit@1 | Hit@3 | Hit@5 | Hit@10 | Recall@5 | Recall@10 | MRR |
|---|---|---|---|---|---|---|---|
| BM25 | 56.3% | 78.1% | 84.4% | 93.8% | 65.2% | 81.1% | 0.684 |
| BM25 + 单查询扩展 | 65.6% | 87.5% | 93.8% | **100%** | 68.8% | 84.3% | 0.769 |
| BM25 + 扩展 + 意图加权（当前默认） | **65.6%** | **90.6%** | **93.8%** | **100%** | **70.9%** | **86.9%** | **0.772** |
| BM25 + 多查询 RRF | 56.3% | 78.1% | 84.4% | 93.8% | 63.1% | 74.9% | 0.666 |

分类 Hit@10（当前默认）：boundary 100%、calculation 100%、cross_table 100%、fuzzy 100%、multi_entity 100%、rules 100%、time 100%。

### 结论
1. 查询扩展有效：把口语（“网盘”“两百以内”“安装费”）映射到知识库 canonical 词后，Hit@10 93.8% → 100%，MRR +0.088。
2. 规则意图加权有效：问“能不能/违约/结转/首月”时对 rule chunk 加权，Recall@10 84.3% → 86.9%。
3. 多查询 RRF 是负结果：并列融合稀释了原始查询的排序，Recall@10 反而降到 74.9%；**不采用**，保留为消融证据。
4. 剩余未命中主要是“多产品对比题里的某个产品卡未进 top-10”和少量规则卡（R-018/R-019/R-017/R-011/R-012），属于排序与 chunk 粒度问题，不是覆盖缺失。

## 4. 未命中证据清单（下一步优化输入）

- M3 rule:R-018；M4 id:91369051；C1 id:91369085；C2 id:91369074；C5 rule:R-019；C6 rule:R-011
- 04 kw:1000M副宽；09 rule:R-017；11 id:91414842；12 rule:R-011、rule:R-012

## 5. 复现命令

```powershell
$repo = "C:\Users\JABBL\WorkBuddy\2026-11-16-09-42-38\agentic-rag"
$env:PYTHONPATH = "$repo\src;$repo\.pylibs"
$py = "$repo\.venv\Scripts\python.exe"

& $py -m ragbot.ingest.build --out "$repo\data\derived"
& $py -m ragbot.index.bm25
& $py -m ragbot.eval.retrieval
& $py -m ragbot.eval.ablation
& $py -m pytest -q -p no:cacheprovider "$repo\tests"
```

## 6. 阻塞项与请求

1. **WorkBuddy 沟通记录**：`agentic-rag/data/raw/workbuddy_conversation.md` 为 0 字节，请重新保存/粘贴；我会把其中的需求与决策并入证据。
2. **API Key**：`.env` 尚未配置；dense（bge-m3）、rerank、LLM 生成、Judge 评测都需要 key。可先在 `.env.example` 基础上创建 `.env`。
3. **git 身份**：全局 user.name/user.email 为空，暂未 commit；请给一个提交用身份，或允许我用仓库级占位身份。
4. **Dify 基线**：如需 API 级同题对比，请提供 Dify 应用 API Key / Base URL；否则基线采用已记录的人工分（进阶 01-15 约 40/60）。

## 7. 下一阶段（M2 剩余 → M3）

- 混合检索：bge-m3 dense + BM25，RRF 融合 + bge-reranker top-8（有 key 后）。
- v2 固定管线：query 改写 → 子查询拆分 → 检索 → 去重/合并 → 证据组装 → 生成+引用 → 校验；无 key 时先产出证据包与模板回答。
- 答案级评测：确定性事实校验 + 跨模型 Judge（人工校准 κ≥0.7），对比 Dify 40/60 基线。
- Agent 化：工具注册（search_products/get_product/check_availability/calc/get_rules）、规划循环、多轮改写、拒答/注入护栏、trace。
- 文档：本 checkpoint + README + ADR（为何不用纯向量、为何确定性计算、为何自研 loop）。
