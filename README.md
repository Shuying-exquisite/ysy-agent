# ysy-agent

一个轻量、零依赖的服务器状态采集器，通过 HTTP 暴露 **CPU / 内存 / 负载 / 磁盘 / 温度 / 运行时长**，供监控端统一拉取。支持两种采集口径：

- **host 模式**：普通服务器或 Docker 部署，只读挂载宿主机 `/` `/proc` `/sys`，显示整机真实指标；
- **cgroup 模式**：Sandbox/容器部署，读取 cgroup v2 的 CPU、内存配额与实际用量，只显示本容器指标，不把宿主机几十核、几百 GiB 误报成自己的配额；
- **auto 模式（默认）**：检测到有限的 cgroup `memory.max` 时自动用 cgroup 口径，否则用 host 口径。

## 特性

- 零第三方依赖，仅用 Python 标准库
- 内存口径与 `free` / `top` 一致（不采用老内核上失真的 `MemAvailable` 估算值）
- 支持 Bearer Token 鉴权，公网暴露更安全
- 内置 2 秒缓存，避免频繁采样；CPU 采样用两次 `/proc/stat` 差值计算
- 自动识别真实主机名（读宿主 `/etc/hostname`，不是容器 ID），也可用 `AGENT_NAME` 指定显示名
- cgroup 模式按 `cpu.max` / `cpu.stat` 计算 CPU 配额与使用率，按 `memory.max` / `memory.current` 计算内存
- 单文件、镜像小，可重复部署到多台机器；不能跑 Docker 的 Sandbox 也可直接用 Python 原生运行

## 快速开始

### 方式一：Docker（普通服务器，host 模式）

把本目录拷到目标 Linux 机器：

```bash
cd ysy-agent
# 一个参数就是访问令牌（公网暴露时强烈建议设置）
bash deploy.sh my-secret-token
```

`deploy.sh` 会：创建共享网络（若同机跑监测台）、写入 `.env`、构建并启动容器。

验证：

```bash
curl http://127.0.0.1:9100/api/ping
# 带令牌：
curl -H "Authorization: Bearer my-secret-token" http://127.0.0.1:9100/api/status
```

看到 JSON 里含 `cpu` / `mem` / `load` / `disk` 即成功。`mode` 字段会显示本次实际使用的采集口径（`host` 或 `cgroup`）。

### 方式二：Python 原生运行（Sandbox/容器，cgroup 模式）

适用于不能在内部再跑 Docker、但有 cgroup v2 配额的 Sandbox。把仓库克隆到机器上后：

```bash
git clone https://github.com/Shuying-exquisite/ysy-agent.git
cd ysy-agent
AGENT_MODE=cgroup \
AGENT_HOST=127.0.0.1 \
AGENT_NAME="my-sandbox" \
AGENT_DISK_TOTAL=16106127360 \
AGENT_TOKEN="换成你的长随机令牌" \
python3 agent.py
```

上例的 `AGENT_DISK_TOTAL` 是 15 GiB 的字节数，请按自己的磁盘配额修改；cgroup 本身不提供磁盘配额，不设置时会退回文件系统总容量，百分比可能不代表 Sandbox 配额。`AGENT_HOST=127.0.0.1` 表示只允许同机监测台读取；需要跨机拉取时再改监听地址，并务必设置令牌和防火墙限制。

长期运行时建议用 tmux、systemd（若可用）或自己的启动脚本托管，并确保重启后先启动采集器、再启动监测台。

## API

| 端点 | 鉴权 | 说明 |
|---|---|---|
| `GET /api/ping` | 否 | 健康检查，返回 `{"ok":true,...}` |
| `GET /api/status` | 设置了 `AGENT_TOKEN` 时需要 | 返回整机或本容器状态 JSON，`mode` 字段标明口径 |

`/api/status` 返回示例：

```json
{
  "ok": true, "app": "ysy-agent", "version": "1.2", "mode": "host", "host": "my-server",
  "cpu":  {"percent": 12.5, "cores": 4},
  "mem":  {"percent": 62.5, "used": 594518016, "total": 951910400, "available": 204500992},
  "load": {"percent": 4.0, "load1": 0.08, "load5": 0.05, "load15": 0.06},
  "disk": {"percent": 33.5, "used": 6103212032, "total": 18238930944},
  "temp": null, "uptime": "38天 6小时", "ts": 1794888249.67
}
```

- host 模式的 `mem.percent` 口径 = `(total - free - buffers - cached - sreclaimable) / total`，与 `free` 一致
- cgroup 模式的内存总量取 `memory.max`，已用取 `memory.current - inactive_file`；CPU 核数取 `cpu.max` 配额（可为 2.2 这类小数），使用率按 `cpu.stat` 的 `usage_usec` 差值计算
- cgroup 模式无独立 loadavg，`load` 用等效忙碌核数近似；磁盘已用为 `AGENT_DISK_PATHS` 目录实际占用合计，后台每 60 秒刷新
- `temp` 为摄氏度；x86 机器通常无 thermal zone，返回 `null` 属正常
- 字节字段单位均为 bytes

## 配置

通过环境变量（写入 `.env` 或 `docker-compose.yml`）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `AGENT_HOST` | `127.0.0.1` | 监听地址；Docker compose 已设为 `0.0.0.0`，原生同机部署建议保持 `127.0.0.1` |
| `AGENT_PORT` | `9100` | 监听端口 |
| `AGENT_TOKEN` | 空 | Bearer 令牌；留空则任何人可读，仅限内网使用 |
| `AGENT_MODE` | `auto` | `auto` / `host` / `cgroup`；auto 检测到有限 `memory.max` 时用 cgroup |
| `AGENT_NAME` | 自动识别 | 状态 JSON 中的显示名称 |
| `AGENT_DISK_TOTAL` | `0` | cgroup 模式磁盘配额（字节）；为 0 时退回文件系统总容量 |
| `AGENT_DISK_PATHS` | `/root,/usr/local,/var,/tmp,/etc,/home,/opt,/srv` | cgroup 模式统计磁盘占用的目录，逗号分隔 |
| `AGENT_CGROUP_PATH` | `/sys/fs/cgroup` | cgroup v2 挂载路径 |

端口冲突时改 `docker-compose.yml` 里 `ports` 左侧（如 `19100:9100`），拉取端地址同步改。

## 安全建议

- 公网暴露务必设置 `AGENT_TOKEN`，并用防火墙/安全组只放行监控端 IP
- 令牌通过 `.env` 传入，`.env` 已加入 `.gitignore`，不会进版本库

## License

MIT
