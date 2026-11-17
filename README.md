# ysy-agent

一个轻量、零依赖的服务器状态采集器。以 Docker 容器方式部署到任意 Linux 服务器，通过 HTTP 暴露该机器的 **CPU / 内存 / 负载 / 磁盘 / 温度 / 运行时长**，供监控端统一拉取。

目标机**无需安装面板、无需任何 API 密钥**——容器以只读方式挂载宿主机 `/` `/proc` `/sys`，读到的是整机真实指标，不是容器自身数据。

## 特性

- 零第三方依赖，仅用 Python 标准库
- 内存口径与 `free` / `top` 一致（不采用老内核上失真的 `MemAvailable` 估算值）
- 支持 Bearer Token 鉴权，公网暴露更安全
- 内置 2 秒缓存，避免频繁采样；CPU 采样用两次 `/proc/stat` 差值计算
- 自动识别真实主机名（读宿主 `/etc/hostname`，不是容器 ID）
- 单文件、镜像小，可重复部署到多台机器

## 快速开始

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

看到 JSON 里含 `cpu` / `mem` / `load` / `disk` 即成功。

## API

| 端点 | 鉴权 | 说明 |
|---|---|---|
| `GET /api/ping` | 否 | 健康检查，返回 `{"ok":true,...}` |
| `GET /api/status` | 设置了 `AGENT_TOKEN` 时需要 | 返回整机状态 JSON |

`/api/status` 返回示例：

```json
{
  "ok": true, "app": "ysy-agent", "version": "1.1", "host": "my-server",
  "cpu":  {"percent": 12.5, "cores": 4},
  "mem":  {"percent": 62.5, "used": 594518016, "total": 951910400, "available": 204500992},
  "load": {"percent": 4.0, "load1": 0.08, "load5": 0.05, "load15": 0.06},
  "disk": {"percent": 33.5, "used": 6103212032, "total": 18238930944},
  "temp": null, "uptime": "38天 6小时", "ts": 1794888249.67
}
```

- `mem.percent` 口径 = `(total - free - buffers - cached - sreclaimable) / total`，与 `free` 一致
- `temp` 为摄氏度；x86 机器通常无 thermal zone，返回 `null` 属正常
- 字节字段单位均为 bytes

## 配置

通过环境变量（写入 `.env` 或 `docker-compose.yml`）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `AGENT_PORT` | `9100` | 容器内监听端口 |
| `AGENT_TOKEN` | 空 | Bearer 令牌；留空则任何人可读，仅限内网使用 |

端口冲突时改 `docker-compose.yml` 里 `ports` 左侧（如 `19100:9100`），拉取端地址同步改。

## 安全建议

- 公网暴露务必设置 `AGENT_TOKEN`，并用防火墙/安全组只放行监控端 IP
- 令牌通过 `.env` 传入，`.env` 已加入 `.gitignore`，不会进版本库

## License

MIT
