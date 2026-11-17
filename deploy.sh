#!/usr/bin/env bash
# ysy-agent 一键部署脚本（在目标 Linux 服务器上执行）
# 用法： bash deploy.sh [令牌]
set -e

TOKEN="${1:-$AGENT_TOKEN}"
cd "$(dirname "$0")"

# 共享网络：若同机也跑监测台，加入同一网络可让监测台用 http://ysy-agent:9100 访问
docker network inspect monitor-net >/dev/null 2>&1 || docker network create monitor-net >/dev/null

# 写 .env（令牌供 compose 读取）
if [ -n "$TOKEN" ]; then
  echo "AGENT_TOKEN=$TOKEN" > .env
  echo "已设置采集器令牌"
else
  : > .env
  echo "未设置令牌（任何人可读取，仅限内网使用！）"
fi

docker compose up -d --build
echo "---- 部署完成 ----"
docker ps --filter name=ysy-agent --format '{{.Names}} {{.Status}} {{.Ports}}'
echo "健康检查： curl http://127.0.0.1:9100/api/ping"
