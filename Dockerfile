# FrontierBrief 公开版（corpus=cloud_pricing）极简安全生产镜像
# 严格只打包共享内核 + obs + cloud_pricing 子项目 + 公开数据，物理排除联通 5G 私有目录。

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONPATH=/app/src \
    RAGBOT_CORPUS=cloud_pricing

WORKDIR /app

# 仅安装公开版运行所需的最小依赖集合（不装 qdrant/matplotlib/fastembed 等重依赖）
RUN pip install --upgrade pip && \
    pip install \
        "fastapi>=0.115" \
        "uvicorn[standard]>=0.30" \
        "httpx>=0.27" \
        "pydantic>=2.8" \
        "pydantic-settings>=2.4" \
        "jieba>=0.42" \
        "rank-bm25>=0.2.2"

# 创建非 root 运行用户
RUN useradd --create-home --shell /usr/sbin/nologin appuser

# 精确白名单拷贝公开代码与公开语料数据
COPY pyproject.toml ./
COPY src/ragbot/__init__.py ./src/ragbot/__init__.py
COPY src/ragbot/core ./src/ragbot/core
COPY src/ragbot/obs ./src/ragbot/obs
COPY src/ragbot/corpora/__init__.py ./src/ragbot/corpora/__init__.py
COPY src/ragbot/corpora/router.py ./src/ragbot/corpora/router.py
COPY src/ragbot/corpora/cloud_pricing ./src/ragbot/corpora/cloud_pricing
COPY data/public/cloud_pricing ./data/public/cloud_pricing

# 预留可写持久化目录挂载点（挂载宿主机 ./runtime_data/traces.db）
RUN mkdir -p /app/runtime_data && chown -R appuser:appuser /app

USER appuser

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" || exit 1

CMD ["uvicorn", "ragbot.corpora.cloud_pricing.serve.app:app", "--host", "0.0.0.0", "--port", "8000"]
