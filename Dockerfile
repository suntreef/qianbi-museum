FROM python:3.15-slim

WORKDIR /app

# RapidOCR 的 opencv 运行需要的系统库；tzdata 保证容器内日志/备份时间是北京时间
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 tzdata \
    && rm -rf /var/lib/apt/lists/*
ENV TZ=Asia/Shanghai

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 预下载 Indra 模型进镜像（构建环境可访问 HF）：运行时缓存命中、完全离线。
# 预热失败不静默吞掉：构建日志明确告警，运行时仍会重试下载或降级 RapidOCR。
ENV HF_HOME=/app/hf-cache
RUN python -c "import indra_ocr; indra_ocr.load(threads=2)" \
    || echo "::warning::Indra 模型预热失败——运行时会重试下载或降级 RapidOCR"

COPY app ./app
COPY docker-entrypoint.py /usr/local/bin/docker-entrypoint.py

# 非 root 运行：入口脚本先修正存量 data/ 属主再降权到 app 用户
RUN useradd --system --uid 10001 --home-dir /app app \
    && chmod +x /usr/local/bin/docker-entrypoint.py \
    && chmod -R a+rX /app \
    && mkdir -p /app/data /app/hf-cache && chown app:app /app/data \
    && chown -R app:app /app/hf-cache

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4)" || exit 1
ENTRYPOINT ["python", "/usr/local/bin/docker-entrypoint.py"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
