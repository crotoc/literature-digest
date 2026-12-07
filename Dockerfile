# ScholarMind（原 literature-digest-v2）：一个镜像，三个进程（web / worker / bot），由 docker-compose.prod.yml 分别起。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PROJECT_ROOT=/app TZ=UTC
WORKDIR /app

# 依赖层单独缓存：只有 pyproject 变了才重装
COPY pyproject.toml ./
RUN python - <<'PY' > /tmp/requirements.txt && pip install -r /tmp/requirements.txt
import tomllib
print("\n".join(tomllib.load(open("pyproject.toml", "rb"))["project"]["dependencies"]))
PY

COPY . .
# 源码原地用（模板/静态文件/迁移/扩展目录都要在 /app 下）；装成 editable 只为让包可 import
RUN pip install --no-deps -e .

EXPOSE 18002
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18002"]
