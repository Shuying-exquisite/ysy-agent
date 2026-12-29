# -*- coding: utf-8 -*-
"""
ysy-agent · 轻量服务器状态采集器（零依赖）
--------------------------------------------------
支持两种采集口径：
  host   普通服务器/Docker 部署，只读挂载宿主机 /proc /sys /，显示整机指标
  cgroup Sandbox/容器部署，读取 cgroup v2 配额，只显示本容器指标
  auto   默认自动识别：检测到有限的 cgroup 内存配额时用 cgroup，否则用 host

通过 HTTP 暴露 CPU / 内存 / 负载 / 磁盘 / 温度，供「面板在线监测台」统一拉取。

端点：
  GET /api/status   返回系统状态 JSON（需 Bearer token 时须带 Authorization: Bearer <token>）
  GET /api/ping     健康检查，返回 {"ok": true}
  GET /             同上，浏览器打开便于验证

环境变量：
  AGENT_HOST       监听地址，默认 127.0.0.1；Docker 部署由 compose 设为 0.0.0.0
  AGENT_PORT       监听端口，默认 9100
  AGENT_TOKEN      Bearer 令牌，留空则不做鉴权（建议公网暴露时设置）
  AGENT_MODE       auto（默认）/ host / cgroup
  AGENT_NAME       显示名称，留空则自动识别主机名
  AGENT_DISK_TOTAL cgroup 模式的磁盘配额（字节）；Sandbox 无法从 cgroup 推导时建议设置
  AGENT_DISK_PATHS cgroup 模式统计磁盘占用的目录，逗号分隔
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BIND_HOST = os.environ.get("AGENT_HOST", "127.0.0.1")
PORT = int(os.environ.get("AGENT_PORT", "9100"))
TOKEN = os.environ.get("AGENT_TOKEN", "") or ""
MODE = (os.environ.get("AGENT_MODE", "auto") or "auto").strip().lower()
AGENT_NAME = (os.environ.get("AGENT_NAME", "") or "").strip()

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

VERSION = "1.2"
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


def _cpu_percent_host():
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



# ---- cgroup v2 口径：只显示本容器/Sandbox，不显示宿主机 ----
CG = os.environ.get("AGENT_CGROUP_PATH", "/sys/fs/cgroup")
try:
    DISK_TOTAL = int(os.environ.get("AGENT_DISK_TOTAL", "0") or "0")
except ValueError:
    DISK_TOTAL = 0
DISK_PATHS = [x for x in os.environ.get(
    "AGENT_DISK_PATHS", "/root,/usr/local,/var,/tmp,/etc,/home,/opt,/srv").split(",") if x]
_DISK_CACHE = {"used": 0, "ts": 0.0}


def _cg(name):
    try:
        with open(os.path.join(CG, name)) as f:
            return f.read().strip()
    except Exception:
        return ""


def _cg_int(name):
    try:
        return int(_cg(name))
    except Exception:
        return 0


def _cpu_quota_limit():
    parts = _cg("cpu.max").split()
    if len(parts) == 2 and parts[0] != "max":
        try:
            return max(0.01, int(parts[0]) / int(parts[1]))
        except Exception:
            pass
    return None


def _cpu_quota():
    limit = _cpu_quota_limit()
    if limit is not None:
        return limit
    # 无 CPU 配额时退到 cpuset 可见核数
    cpus = _cg("cpuset.cpus.effective") or _cg("cpuset.cpus")
    n = 0
    for seg in cpus.split(","):
        seg = seg.strip()
        if "-" in seg:
            a, b = seg.split("-", 1)
            try:
                n += int(b) - int(a) + 1
            except Exception:
                pass
        elif seg:
            n += 1
    return float(n or (os.cpu_count() or 1))


def _cpu_usage_usec():
    for line in _cg("cpu.stat").splitlines():
        if line.startswith("usage_usec "):
            try:
                return int(line.split()[1])
            except Exception:
                return None
    return None


def _cpu_percent_cgroup(quota):
    a = _cpu_usage_usec()
    if a is None:
        return None
    t0 = time.time()
    time.sleep(0.2)
    b = _cpu_usage_usec()
    dt = time.time() - t0
    if b is None or dt <= 0:
        return 0.0
    return round(max(0.0, min(100.0, 100.0 * (b - a) / (dt * 1e6 * quota))), 1)


def _mem_cgroup():
    total = _cg_int("memory.max")
    current = _cg_int("memory.current")
    inactive = 0
    for line in _cg("memory.stat").splitlines():
        if line.startswith("inactive_file "):
            try:
                inactive = int(line.split()[1])
            except Exception:
                pass
    # used = current - inactive_file（可回收文件缓存），接近 free 的 used 口径
    used = max(0, current - inactive)
    if total and used > total:
        used = total
    avail = max(0, total - used) if total else 0
    pct = round(100.0 * used / total, 1) if total else 0.0
    return pct, used, total, avail


def _disk_used_cgroup(force=False):
    now = time.time()
    if not force and _DISK_CACHE["ts"] and now - _DISK_CACHE["ts"] < 60:
        return _DISK_CACHE["used"]
    total = 0
    seen = set()
    for base in DISK_PATHS:
        for root, dirs, files in os.walk(base, followlinks=False):
            for name in files:
                fp = os.path.join(root, name)
                try:
                    st = os.lstat(fp)
                except Exception:
                    continue
                key = (st.st_dev, st.st_ino)
                if st.st_nlink > 1 and key in seen:
                    continue
                seen.add(key)
                total += getattr(st, "st_blocks", 0) * 512
    _DISK_CACHE["used"], _DISK_CACHE["ts"] = total, now
    return total


def _disk_total_cgroup():
    if DISK_TOTAL > 0:
        return DISK_TOTAL
    try:
        st = os.statvfs("/")
        return st.f_blocks * st.f_frsize
    except Exception:
        return 0


def _uptime_cgroup_txt():
    try:
        btime = 0
        with open("/proc/stat") as f:
            for line in f:
                if line.startswith("btime "):
                    btime = int(line.split()[1])
                    break
        with open("/proc/1/stat") as f:
            start_ticks = int(f.read().rsplit(")", 1)[1].split()[19])
        hz = os.sysconf("SC_CLK_TCK")
        age = max(0, int(time.time() - (btime + start_ticks / hz)))
        return f"{age // 86400}天 {age % 86400 // 3600}小时"
    except Exception:
        return "—"


def _host_name():
    if AGENT_NAME:
        return AGENT_NAME
    try:
        # 容器 hostname 是随机 ID；优先读挂进来的宿主 /etc/hostname，
        # 再退到宿主 /proc/sys/kernel/hostname（部分环境该值是容器 namespace）。
        for path in (HOST_ROOT + "/etc/hostname", HOST_PROC + "/sys/kernel/hostname"):
            try:
                with open(path) as f:
                    host = f.read().strip()
                if host and len(host) < 64 and not all(c in "0123456789abcdef" for c in host):
                    return host
            except Exception:
                continue
    except Exception:
        pass
    return os.uname().nodename


def _collect_cgroup(now):
    quota = _cpu_quota()
    cpu = _cpu_percent_cgroup(quota)
    mem_pct, mem_used, mem_total, mem_avail = _mem_cgroup()
    # 容器无独立 loadavg：用等效忙碌核数近似 load，percent 与 CPU 使用率一致
    busy = round((cpu or 0) / 100.0 * quota, 2)
    disk_used = _DISK_CACHE["used"]  # 后台线程刷新，避免 du 阻塞请求
    disk_total = _disk_total_cgroup()
    disk_pct = round(100.0 * disk_used / disk_total, 1) if disk_total else 0.0
    return {
        "ok": True,
        "app": "ysy-agent",
        "version": VERSION,
        "mode": "cgroup",
        "host": _host_name(),
        "cpu": {"percent": cpu, "cores": round(quota, 2)},
        "mem": {"percent": mem_pct, "used": mem_used, "total": mem_total, "available": mem_avail},
        "load": {"percent": cpu if cpu is not None else 0.0, "load1": busy, "load5": busy, "load15": busy},
        "disk": {"percent": disk_pct, "used": disk_used, "total": disk_total},
        "temp": None,
        "uptime": _uptime_cgroup_txt(),
        "ts": now,
    }


def _disk_loop():
    while True:
        try:
            _disk_used_cgroup(force=True)
        except Exception:
            pass
        time.sleep(60)


def _effective_mode():
    if MODE in ("host", "cgroup"):
        return MODE
    # 有限的 memory.max 是容器/Sandbox 配额的明确信号；
    # 普通 Docker 宿主机采集通常没有内存上限，继续显示整机指标。
    return "cgroup" if _cg_int("memory.max") > 0 else "host"


def _collect_host(now) -> dict:
    cpu = _cpu_percent_host()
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

    result = {
        "ok": True,
        "app": "ysy-agent",
        "version": VERSION,
        "mode": "host",
        "host": _host_name(),
        "cpu": {"percent": cpu, "cores": cores},
        "mem": {"percent": mem_pct, "used": mem_used, "total": mem_total, "available": mem_avail},
        "load": {"percent": load_pct, "load1": load1, "load5": load5, "load15": load15},
        "disk": {"percent": disk_pct, "used": disk_used, "total": disk_total},
        "temp": _temp(),
        "uptime": uptime_txt,
        "ts": now,
    }
    return result


def collect() -> dict:
    global _CACHE, _CACHE_TS
    now = time.time()
    if _CACHE and (now - _CACHE_TS) < _TTL:
        return dict(_CACHE)
    result = _collect_cgroup(now) if _effective_mode() == "cgroup" else _collect_host(now)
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
    mode = _effective_mode()
    if mode == "cgroup":
        threading.Thread(target=_disk_loop, daemon=True).start()
    srv = ThreadingHTTPServer((BIND_HOST, PORT), Handler)
    print(f"ysy-agent v{VERSION} 监听 {BIND_HOST}:{PORT}，采集模式: {mode}")
    print(f"挂载: root={HOST_ROOT} proc={HOST_PROC} sys={HOST_SYS}")
    print(f"鉴权: {'Bearer token' if TOKEN else '关闭（任何人可读）'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
