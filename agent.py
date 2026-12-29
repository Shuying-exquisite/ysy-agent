# -*- coding: utf-8 -*-
"""
ysy-agent · 轻量服务器状态采集器（零依赖）
--------------------------------------------------
部署到任意一台 Linux 服务器（Docker 容器），以只读方式挂载宿主机
/proc /sys / ，通过 HTTP 暴露该机器的 CPU / 内存 / 负载 / 磁盘 / 温度。
供「面板在线监测台」统一拉取，无需在目标机安装面板或 API 密钥。

端点：
  GET /api/status   返回系统状态 JSON（需 Bearer token 时须带 Authorization: Bearer <token>）
  GET /api/ping     健康检查，返回 {"ok": true}
  GET /             同上，浏览器打开便于验证

环境变量：
  AGENT_PORT   监听端口，默认 9100
  AGENT_TOKEN  Bearer 令牌，留空则不做鉴权（建议公网暴露时设置）
"""
from __future__ import annotations

import json
import os
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = int(os.environ.get("AGENT_PORT", "9100"))
TOKEN = os.environ.get("AGENT_TOKEN", "") or ""

# 宿主机挂载点（docker-compose 把宿主 / /proc /sys 挂到这些路径）
HOST_ROOT = os.environ.get("HOST_ROOT", "/host")
HOST_PROC = os.environ.get("HOST_PROC", "/host/proc")
HOST_SYS = os.environ.get("HOST_SYS", "/host/sys")

# 若未在容器内（本地直跑调试），回退到真实根
if not os.path.exists(HOST_PROC):
    HOST_PROC = "/proc"
if not os.path.exists(HOST_SYS):
    HOST_SYS = "/sys"
if not os.path.exists(HOST_ROOT):
    HOST_ROOT = "/"

VERSION = "1.1"
_CACHE: dict = {}
_CACHE_TS: float = 0.0
_TTL = 1.0


def _read_cpu_stat():
    try:
        with open(HOST_PROC + "/stat") as f:
            parts = f.readline().split()
        if parts[0] != "cpu":
            return None
        vals = [int(x) for x in parts[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return sum(vals), idle
    except Exception:
        return None


def _cpu_percent():
    a = _read_cpu_stat()
    if a is None:
        return None
    time.sleep(0.2)
    b = _read_cpu_stat()
    if b is None or b[0] <= a[0]:
        return 0.0
    return round(max(0.0, min(100.0, 100.0 * (1.0 - (b[1] - a[1]) / (b[0] - a[0])))), 1)


def _temp():
    # 尝试常见 thermal zone
    for z in range(0, 10):
        p = f"{HOST_SYS}/class/thermal/thermal_zone{z}/temp"
        try:
            with open(p) as f:
                v = int(f.read().strip())
            return round(v / 1000.0, 1) if v > 1000 else round(float(v), 1)
        except Exception:
            continue
    return None


def collect() -> dict:
    global _CACHE, _CACHE_TS
    now = time.time()
    if _CACHE and (now - _CACHE_TS) < _TTL:
        return dict(_CACHE)

    cpu = _cpu_percent()
    try:
        cores = os.cpu_count() or 1
    except Exception:
        cores = 1

    # 内存口径与 free/top 一致：used = total - free - buffers - cached - sreclaimable
    # （MemAvailable 在老内核 3.10 上是估算值，偏高失真，故不作为主口径）
    mi = {}
    try:
        with open(HOST_PROC + "/meminfo") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    try:
                        mi[k.strip()] = int(v.strip().split()[0]) * 1024
                    except (ValueError, IndexError):
                        pass
    except Exception:
        pass
    mem_total = mi.get("MemTotal", 0)
    mem_free = mi.get("MemFree", 0)
    buffers = mi.get("Buffers", 0)
    cached = mi.get("Cached", 0)
    sreclaim = mi.get("SReclaimable", 0)
    mem_avail = mi.get("MemAvailable", 0)
    mem_used = max(0, mem_total - mem_free - buffers - cached - sreclaim)
    if not mem_used:   # 极老内核缺字段时回退
        mem_used = max(0, mem_total - mem_avail)
    mem_pct = round(100.0 * mem_used / mem_total, 1) if mem_total else 0.0

    load1 = load5 = load15 = 0.0
    try:
        with open(HOST_PROC + "/loadavg") as f:
            lp = f.read().split()
        load1, load5, load15 = float(lp[0]), float(lp[1]), float(lp[2])
    except Exception:
        pass
    load_pct = round(min(100.0, 100.0 * load1 / cores), 1) if cores else 0.0

    disk_total = disk_used = 0
    try:
        st = os.statvfs(HOST_ROOT)
        disk_total = st.f_blocks * st.f_frsize
        disk_used = (st.f_blocks - st.f_bfree) * st.f_frsize
    except Exception:
        pass
    disk_pct = round(100.0 * disk_used / disk_total, 1) if disk_total else 0.0

    try:
        uptime_s = int(float(open(HOST_PROC + "/uptime").read().split()[0]))
        uptime_txt = f"{uptime_s // 86400}天 {uptime_s % 86400 // 3600}小时"
    except Exception:
        uptime_txt = "—"

    try:
        # 容器 hostname 是随机 ID；优先读挂进来的宿主 /etc/hostname，
        # 再退到宿主 /proc/sys/kernel/hostname（部分环境该值是容器 namespace）。
        host = ""
        for p in (HOST_ROOT + "/etc/hostname", HOST_PROC + "/sys/kernel/hostname"):
            try:
                _h = open(p).read().strip()
                if _h and len(_h) < 64 and not all(c in "0123456789abcdef" for c in _h):
                    host = _h
                    break
            except Exception:
                continue
        if not host:
            host = os.uname().nodename
    except Exception:
        host = os.uname().nodename

    result = {
        "ok": True,
        "app": "ysy-agent",
        "version": VERSION,
        "host": host,
        "cpu": {"percent": cpu, "cores": cores},
        "mem": {"percent": mem_pct, "used": mem_used, "total": mem_total, "available": mem_avail},
        "load": {"percent": load_pct, "load1": load1, "load5": load5, "load15": load15},
        "disk": {"percent": disk_pct, "used": disk_used, "total": disk_total},
        "temp": _temp(),
        "uptime": uptime_txt,
        "ts": now,
    }
    _CACHE, _CACHE_TS = result, now
    return dict(result)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ysy-agent/" + VERSION

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, obj, ctype="application/json; charset=utf-8"):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _authorized(self):
        if not TOKEN:
            return True
        return (self.headers.get("Authorization", "") or "").strip() == "Bearer " + TOKEN

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/api/ping", "/"):
            self._send(200, {"ok": True, "app": "ysy-agent", "version": VERSION})
            return
        if path == "/api/status":
            if not self._authorized():
                self._send(401, {"ok": False, "error": "unauthorized"})
                return
            self._send(200, collect())
            return
        self._send(404, {"ok": False, "error": "not found"})


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"ysy-agent v{VERSION} 监听 0.0.0.0:{PORT}")
    print(f"挂载: root={HOST_ROOT} proc={HOST_PROC} sys={HOST_SYS}")
    print(f"鉴权: {'Bearer token' if TOKEN else '关闭（任何人可读）'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
