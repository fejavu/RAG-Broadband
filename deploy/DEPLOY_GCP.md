# `pricing.frontierbrief.app` GCP 部署与定时采集运维手册

## 1. 服务器与防火墙（使用 GCP $380 免费试用赠金）
1. 创建 Compute Engine VM：**Debian 12 / Ubuntu 22.04 LTS**，机型 **`e2-small`（2GB RAM）或 `e2-medium`（4GB RAM）**，磁盘 20GB。
2. 防火墙放行入站 TCP `80` / `443`（不要把 `8000` 端口暴露给公网，仅由 Caddy 反代访问）。
3. 在 Cloudflare DNS 为二级域名 `pricing.frontierbrief.app` 添加 `A` 记录指向 VM 外网 IP（建议开启橙色云朵 Proxy，并在 SSL/TLS 选 **Full (strict)**）。

## 2. 安装 Docker 与准备公开仓库
```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
# 拉取仅含 cloud_pricing 公开代码的独立仓库到 /opt/frontierbrief
git clone <你的独立公开仓库地址> /opt/frontierbrief
cd /opt/frontierbrief
cp .env.example .env
# 允许容器内非 root 用户 appuser 写入 SQLite traces.db
mkdir -p runtime_data && chmod 777 runtime_data
```

## 3. 填写 `.env` 关键环境变量（切勿入库）
- **LLM 主备通道**：填入 `GEMINI_API_KEY`（Google AI Pro 每月 $10 额度）与 `GEMINI_MODEL`，可选填 `DEEPSEEK_API_KEY` 作为自动容灾兜底。
- **公网防刷**：`TRUST_PROXY=true`、`CF_TURNSTILE_SITE_KEY`、`CF_TURNSTILE_SECRET_KEY`、`DAILY_BUDGET_CNY=5.0`。
- **Grok Bot Webhook 直推**：填入从 Grok Bot 面板复制的 `GROK_BOT_WEBHOOK_URL`、`GROK_BOT_WEBHOOK_KEY`、`GROK_BOT_AUTH_HEADER=bearer`（如需 GitHub 风格签名改设为 `hmac`）。
- **可选自动提 PR / SMTP 兜底**：`GITHUB_REPO`、`GITHUB_TOKEN`（细粒度 Pull requests: Read/Write）、`SMTP_*`。

## 4. 启动 HTTPS Web 服务（SSE 无缓冲流式）
```bash
docker compose up -d --build
curl -sS https://pricing.frontierbrief.app/api/health
```

## 5. 启用每日定时定价采集（GCP systemd timer）
```bash
python3 -m venv /opt/frontierbrief/.venv
/opt/frontierbrief/.venv/bin/pip install httpx pydantic pydantic-settings jieba rank-bm25
sudo cp deploy/systemd/frontierbrief-collector.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now frontierbrief-collector.timer
# 手动演练一次（不落快照、不发通知；须指定 PYTHONPATH 或先 pip install -e .）
PYTHONPATH=/opt/frontierbrief/src /opt/frontierbrief/.venv/bin/python -m ragbot.corpora.cloud_pricing.collector.pipeline --dry-run --sources openai openrouter
```

## 6. 日常自动更新上线流程（选项 B：熔断放行即自动入库 + Grok Bot 巡检）
1. 每日 03:00 UTC 采集器抓取 **18 处全球原厂官方定价源 + 4 家聚合平台（共 22 个源）** 快照并执行 Unified Diff。
2. 对新增或内容变动的源站自动执行双引擎结构化抽取（OpenRouter 确定性 JSON 解析 + 原厂 HTML → Gemini/DeepSeek 严格 JSON 抽取），安全合并生成候选 `models.json`（永久保留已有核心验证模型不被误删）。
3. 自动执行 `validate_price_patch`（`>5×` 价格突变与 `>20%` 批量误删硬熔断）：
   - **通过**：原子写入 `models.json` → 立即重建 `chunks.json` 与 `bm25.json` → 自动重启 `web` 容器热更新 → 推送变动摘要给 Grok Bot 供你事后抽检；
   - **熔断拦截**：绝不写入 `models.json`、绝不重启 `web`，立即推送 `price_anomaly_alert` 告警给 Grok Bot。
4. 若需切回严格人工审核 PR 模式，去掉 `systemd` 参数 `--apply-json` 并配置 `GITHUB_REPO` / `GITHUB_TOKEN` 调用 `create_github_pr` 即可。

## 7. 启用 GitHub Actions 自动部署（SSH + Docker Compose）
前提：已按上文完成首次克隆、`.env` 填写与 `docker compose up -d --build`。自动部署只更新 `/opt/frontierbrief` 上的 `main`，**不会覆盖** `.env` 或 `runtime_data/`。

1. **在 GCE 上生成专用 ed25519 部署密钥**（用实际登录用户执行，例如 `ubuntu`）：
```bash
ssh-keygen -t ed25519 -C "github-actions-frontierbrief-deploy" -f ~/.ssh/frontierbrief_gha_deploy -N ""
cat ~/.ssh/frontierbrief_gha_deploy.pub >> ~/.ssh/authorized_keys
chmod 700 ~/.ssh && chmod 600 ~/.ssh/authorized_keys ~/.ssh/frontierbrief_gha_deploy
# 确认该用户可无密码执行 docker compose（通常已加入 docker 组）
docker compose version
```
2. **配置 GitHub Repository Secrets**（Settings → Secrets and variables → Actions）：
   - 必填：`GCE_HOST`（VM 外网 IP 或域名）、`GCE_USER`（SSH 用户）、`GCE_SSH_KEY`（`~/.ssh/frontierbrief_gha_deploy` 私钥全文，含 BEGIN/END 行）。
   - 可选：`GCE_PORT`（默认 `22`）、`GCE_DEPLOY_PATH`（默认 `/opt/frontierbrief`）。
3. 之后每次 **push / merge 到 `main`** 都会触发 `.github/workflows/deploy.yml`：SSH 登录 GCE → 安全更新代码 → `docker compose up -d --build` → 在 `web` 容器内请求 `/api/health` → `docker image prune -f`。并发合并会按 `deploy-gce` 队列依次部署。
4. **手动触发**：GitHub 仓库页打开 **Actions → Deploy GCE Docker Compose → Run workflow**（`workflow_dispatch`）。
5. 每日采集器若已就地改写受版本控制的 `models.json` / `chunks.json` / `bm25.json`：当本次 `main` 提交**没有**改这些文件时，部署会保留服务器上更新鲜的采集结果；若提交**有意改了**这些文件，则以 Git 中的版本为准。
