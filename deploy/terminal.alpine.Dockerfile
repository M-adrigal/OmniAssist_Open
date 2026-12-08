# 最小终端沙箱镜像（Alpine，适合国内网络/无 Ubuntu base 的环境）
# 先准备基础 rootfs：
#   curl -L -o /tmp/alpine.tar.gz \
#     https://mirrors.aliyun.com/alpine/v3.21/releases/aarch64/alpine-minirootfs-3.21.3-aarch64.tar.gz
#   docker import /tmp/alpine.tar.gz omniassist-alpine:3.21
#   docker build -f deploy/terminal.alpine.Dockerfile -t omniassist-terminal:alpine .
FROM omniassist-alpine:3.21
RUN sed -i 's#https://dl-cdn.alpinelinux.org#https://mirrors.aliyun.com#g' /etc/apk/repositories \
    && apk add --no-cache bash python3 py3-pip curl git jq less nano procps ripgrep ca-certificates \
    && rm -rf /var/cache/apk/*
WORKDIR /workspace
CMD ["/bin/bash"]
