# 离线/内网部署备用：以本机已有的 omniassist-terminal:alpine 为基座，
# 不依赖 Docker Hub 拉取 python:3.12-slim。
FROM omniassist-terminal:alpine

COPY requirements.sandbox.txt /tmp/requirements.sandbox.txt
RUN python3 -m pip install --break-system-packages --no-cache-dir -r /tmp/requirements.sandbox.txt

WORKDIR /tmp
