FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    AICHECKER_HOST=0.0.0.0 \
    AICHECKER_PORT=8787 \
    TZ=Asia/Shanghai

WORKDIR /app

# 运行依赖（含 tiktoken 精确计数）
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
 && pip install --no-cache-dir "psycopg[binary]>=3.1" \
 && apt-get update && apt-get install -y --no-install-recommends curl tzdata \
 && rm -rf /var/lib/apt/lists/*

COPY . .

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=3 \
  CMD ["python", "tools/healthcheck.py"]

# --scan: 启动前先做一次同机面板自动发现
CMD ["python", "run.py", "--scan"]
