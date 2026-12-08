# 用户 Skill 执行镜像：只含 Python 与 requirements.sandbox.txt 的通用依赖。
# 构建：bash scripts/build_skill_sandbox.sh
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

COPY requirements.sandbox.txt /tmp/requirements.sandbox.txt
RUN pip install --no-cache-dir -r /tmp/requirements.sandbox.txt \
    && useradd --create-home --uid 10001 sandbox

WORKDIR /tmp
USER sandbox
