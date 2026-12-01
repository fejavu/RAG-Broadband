# 数据卡：联通智家 5G 产品知识库

最后更新：2026-12-01（M1 版本）

## 1. 数据来源

| 来源 | 内容 | 位置 | 是否公开 |
|---|---|---|---|
| 联通智家 5G 产品页（HTML 快照） | 套餐、产品、促销、办理规则 | `data/raw/frame_4.html`（2.8 MB，未入库） | 页面为公开产品介绍；快照不入仓库 |
| WorkBuddy 沟通记录（已脱敏） | 用户咨询场景、口语化表达、意图分布 | `data/raw/workbuddy_conversation.md`（**当前 0 字节，缺失**） | 不入仓库 |
| 手工整理的清洗版 Markdown | 结构化后的产品/规则文本 | `data/corpus/联通智家5G全家福_清洗版.md`（未入库） | 不入仓库 |

## 2. 加工链路

```
frame_4.html ──ingest.html_tables──▶ 原始表格
      ├──products.py──▶ products.json（48 个产品）
      ├──promotions.py─▶ promotions.json（5 个促销）
      ├──rules.py─────▶ rules.json（25 条规则）
      └──corpus───────▶ chunks.json（158 个 chunk：product 48 / summary 48 / promotion 5 / rule 25 / doc 32）
                          └──index/bm25.py──▶ bm25.json（jieba cut_for_search 分词 + BM25Okapi）
```

- 校验：`validate.py` 对价格、月费、证据链接、字段完整性做检查，当前 `validation_report.json` errors = 0。
- 时间性：促销与规则带生效期（如 169 融合减 10 元/月 × 24 月，evidence 91428422），**促销过期会使知识库部分失效**，更新时应重跑 ingest + validate + eval。

## 3. 评测集

- `data/eval/golden_core.json`：35 条 golden case，32 条带可验证目标（`id:` / `rule:` / `kw:`），3 条为拒答用例。
- 指标：Hit@k、Recall@k、MRR，按 category 汇总；脚本 `ragbot.eval.retrieval` / `ablation`。
- 已知漏召：`rule:R-018`、`rule:R-011`、`rule:R-012`、`rule:R-019`、`rule:R-017`、`id:91369051/91369085/91369074/91414842`、`kw:1000M副宽`。

## 4. 隐私与合规

- 沟通记录与原始页面快照不入仓库（`.gitignore` 已排除 `data/raw/`、`data/corpus/`）。
- 仓库内只保留结构化、无个人信息的产品/规则事实与评测用例。
- 产品价格、促销信息属于运营商公开营销信息；引用时注明快照日期，避免被当作实时报价。

## 5. 已知局限

- 产品页是单一时点快照，缺少跨期对比数据，无法做"促销变化"类分析。
- WorkBuddy 沟通记录缺失，用户口语分布只能靠人工示例近似。
- 48 个产品中部分字段（如速率、副宽）文内表述不一致，已在 chunk 中保留原文并标注来源锚点。
