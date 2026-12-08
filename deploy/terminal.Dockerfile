# OmniAssist 终端沙箱镜像（无网络默认；只挂载当前会话 workspace）
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      bash ca-certificates curl git jq less nano procps python3 python3-pip ripgrep \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace
CMD ["/bin/bash"]
