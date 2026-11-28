#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cardputer Zero 软件商店目录 —— 本地轻型服务器（仅 Python3 标准库）

功能：
  1. 托管 cz_apps 交互式目录网页（默认端口 11020）
  2. GET  /api/adb/devices      检查 ADB 设备连接
  3. GET  /api/registry/check   检查仓库（注册表）更新：新增/升级/移除
     POST /api/registry/refresh 同步注册表并重建网页数据
  4. POST /api/deb/download     下载 DEB 到本地缓存（md5 校验）
     POST /api/deb/clear        清空 DEB 缓存
  5. POST /api/install/adb      推送到设备并安装（adb push + dpkg）
  6. POST /api/install/ssh      通过 SSH 安装（scp + sudo dpkg）
  7. GET  /api/downloads        应用下载量（GitHub Release 资产计数，带缓存）
  8. GET/POST /api/settings     SSH 连接设置（host/user/pass），持久化到 settings.json
     POST /api/ssh/test         测试 SSH 连接
  9. GET  /api/job/<id>         任务状态/日志轮询（安装完成后返回 done/error + error 详情）

用法：
  python3 server.py                # 启动服务器
  python3 server.py --open         # 启动服务器并自动打开页面
  python3 server.py --build        # 仅重建 apps_data.json / index.html 后退出
配置（优先级：settings.json > 环境变量 > 默认值）：
  settings.json 由网页「设备与部署」面板保存（ssh_host / ssh_user / ssh_pass / adb），
  含密码，已 gitignore，权限 600，请勿提交到公开仓库。
  环境变量（可选覆盖默认值）：
  CZ_ADB=adb 可执行文件路径
  CZ_SSH_HOST / CZ_SSH_USER / CZ_SSH_PASS
  CZ_REGISTRY_URL=https://cardputerzero.github.io/generated/registry.json
  GITHUB_TOKEN / GH_TOKEN   提高下载量 API 限额（可选）
"""
import argparse
import hashlib
import json
import mimetypes
import os
import shutil
import subprocess
import threading
from datetime import datetime, timezone
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
REGISTRY_FILE = os.path.join(BASE, "registry.json")
APPS_DATA_FILE = os.path.join(BASE, "apps_data.json")
TEMPLATE_FILE = os.path.join(BASE, "index.html.template")
INDEX_FILE = os.path.join(BASE, "index.html")
DEB_DIR = os.path.join(BASE, "debs")
SETTINGS_FILE = os.path.join(BASE, "settings.json")
DOWNLOADS_CACHE_FILE = os.path.join(BASE, "downloads_cache.json")

JOB_LOG_CAP = 2000
CMD_TIMEOUT = 1800

# ---------------------------------------------------------------- 设置（持久化）

SETTINGS_LOCK = threading.Lock()
_SETTINGS_KEYS = ("ssh_host", "ssh_user", "ssh_pass", "adb", "github_token",
                  "registry_url")

DEFAULT_REGISTRY_URL = ("https://cardputerzero.github.io"
                        "/generated/registry.json")


def load_settings():
    """读取运行设置：环境变量作为默认值，settings.json 覆盖之。"""
    s = {
        "ssh_host": os.environ.get("CZ_SSH_HOST", ""),
        "ssh_user": os.environ.get("CZ_SSH_USER", ""),
        "ssh_pass": os.environ.get("CZ_SSH_PASS", ""),
        "adb": os.environ.get("CZ_ADB", ""),
        "github_token": (os.environ.get("GITHUB_TOKEN")
                         or os.environ.get("GH_TOKEN") or ""),
        "registry_url": os.environ.get("CZ_REGISTRY_URL", DEFAULT_REGISTRY_URL),
        "favorites": [],          # 收藏夹：仅存分享码（share_code）
    }
    try:
        with open(SETTINGS_FILE, encoding="utf-8") as f:
            data = json.load(f)
        for k in _SETTINGS_KEYS:
            if isinstance(data.get(k), str):
                s[k] = data[k]
        if isinstance(data.get("favorites"), list):
            s["favorites"] = [str(x).upper() for x in data["favorites"]
                              if isinstance(x, str)]
    except Exception:      # noqa: BLE001  文件不存在/损坏时用默认值
        pass
    return s


def save_settings(update):
    with SETTINGS_LOCK:
        cur = load_settings()
        for k in _SETTINGS_KEYS:
            if isinstance(update.get(k), str):
                cur[k] = update[k]
        if isinstance(update.get("favorites"), list):
            cur["favorites"] = [str(x).upper() for x in update["favorites"]
                                if isinstance(x, str)]
        tmp = SETTINGS_FILE + ".part"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cur, f, ensure_ascii=False, indent=1)
        os.replace(tmp, SETTINGS_FILE)
        try:
            os.chmod(SETTINGS_FILE, 0o600)      # 含密码，收紧权限
        except OSError:
            pass
        return cur

# ---------------------------------------------------------------- 任务管理

JOBS = {}
JOBS_LOCK = threading.Lock()


def start_job(kind, fn, args):
    job = {
        "id": uuid.uuid4().hex[:10],
        "kind": kind,
        "status": "running",          # running | done | error
        "log": [],
        "result": None,
        "error": "",
        "created": time.time(),
    }
    with JOBS_LOCK:
        JOBS[job["id"]] = job

    def run():
        try:
            fn(job, args)
            if job["status"] == "running":
                job["status"] = "done"
        except Exception as exc:      # noqa: BLE001
            jlog(job, "[错误] %s" % exc)
            job["error"] = str(exc)
            job["status"] = "error"

    threading.Thread(target=run, daemon=True).start()
    return job["id"]


def jlog(job, line):
    job["log"].append(line)
    if len(job["log"]) > JOB_LOG_CAP:
        del job["log"][: len(job["log"]) - JOB_LOG_CAP]


def run_cmd(job, cmd, timeout=CMD_TIMEOUT):
    jlog(job, "$ " + " ".join(cmd))
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           text=True, errors="replace", timeout=timeout)
    except FileNotFoundError:
        jlog(job, "[错误] 命令不存在: %s" % cmd[0])
        return 127
    except subprocess.TimeoutExpired:
        jlog(job, "[错误] 命令超时（%ds）" % timeout)
        return 124
    for line in (p.stdout or "").splitlines():
        jlog(job, line)
    jlog(job, "[exit %d]" % p.returncode)
    return p.returncode

# ---------------------------------------------------------------- 注册表

_REMOTE_CACHE = {"at": 0.0, "data": None}     # 远程注册表 30s 内存缓存（减轻重复拉取）


def fetch_registry(use_cache=True):
    now = time.time()
    if (use_cache and _REMOTE_CACHE["data"] is not None
            and now - _REMOTE_CACHE["at"] < 30):
        return _REMOTE_CACHE["data"]
    reg_url = load_settings()["registry_url"]
    sep = "&" if "?" in reg_url else "?"
    url = "%s%sts=%d" % (reg_url, sep, int(now))
    req = urllib.request.Request(url, headers={
        "Cache-Control": "no-cache", "User-Agent": "cz-apps-server/2.0"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    _REMOTE_CACHE.update(at=now, data=data)
    return data


_REG_CACHE = {"mtime": None, "data": None}    # 本地注册表按 mtime 缓存解析结果


def load_local_registry():
    if not os.path.exists(REGISTRY_FILE):
        return {"apps": [], "generated_at": ""}
    try:
        mtime = os.path.getmtime(REGISTRY_FILE)
        if _REG_CACHE["mtime"] == mtime and _REG_CACHE["data"] is not None:
            return _REG_CACHE["data"]
    except OSError:
        mtime = None
    with open(REGISTRY_FILE, encoding="utf-8") as f:
        data = json.load(f)
    _REG_CACHE.update(mtime=mtime, data=data)
    return data


def registry_diff(old, new):
    old_map = {a.get("uuid"): a for a in old.get("apps", [])}
    new_map = {a.get("uuid"): a for a in new.get("apps", [])}
    added = [{"title": a.get("title"), "version": a.get("version"),
              "categories": a.get("categories", [])}
             for u, a in new_map.items() if u not in old_map]
    updated = [{"title": a.get("title"), "old": old_map[u].get("version"),
                "new": a.get("version")}
               for u, a in new_map.items()
               if u in old_map and old_map[u].get("version") != a.get("version")]
    # 仅元数据更新：版本没变但 updated_at 变了（描述/截图/分类等改动）。
    # 两侧时间戳都必须是真实时间（非生成器回填值），否则跳过——
    # 否则 Okou 这类每次重建都被回填 generated_at 的条目会永远误报。
    gen_old = parse_ts(old.get("generated_at"))
    gen_new = parse_ts(new.get("generated_at"))
    meta = []
    for u, a in new_map.items():
        if u not in old_map or old_map[u].get("version") != a.get("version"):
            continue
        ts_old = real_ts(old_map[u].get("updated_at"), gen_old)
        ts_new = real_ts(a.get("updated_at"), gen_new)
        if ts_old is not None and ts_new is not None and ts_old != ts_new:
            meta.append({"title": a.get("title"), "version": a.get("version"),
                         "old": old_map[u].get("updated_at", ""),
                         "new": a.get("updated_at", "")})
    removed = [{"title": old_map[u].get("title"), "version": old_map[u].get("version")}
               for u in old_map if u not in new_map]
    return {
        "local_generated_at": old.get("generated_at", ""),
        "remote_generated_at": new.get("generated_at", ""),
        "local_count": len(old_map),
        "remote_count": len(new_map),
        "added": added,
        "updated": updated,
        "meta": meta,
        "removed": removed,
        "has_changes": bool(added or updated or meta or removed),
    }

# ---------------------------------------------------------------- 网页构建


def parse_ts(v):
    """把注册表里格式不一的时间戳（+00:00 / +08:00 / ...Z）统一成 epoch 秒；
    解析失败返回 None。"""
    if not v:
        return None
    s = str(v).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.fromisoformat(s[:19])
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def real_ts(value, gen_ts):
    """带防御的时间戳：若 ts >= 注册表生成时刻，必为上游生成器回填的假时间
    （如 Okou 每次重建都被回填为 generated_at），返回 None 视为"时间未知"。"""
    ts = parse_ts(value)
    if ts is not None and gen_ts is not None and ts >= gen_ts:
        return None
    return ts


def disp_date(raw, ts):
    """展示用日期：真实时间戳保留原日期字符串；生成器回填的假时间戳清空
    （前端显示为"—"）；无法解析的时间戳保留原样兜底。"""
    raw = raw or ""
    if ts is not None or not raw or parse_ts(raw) is None:
        return raw[:10]
    return ""


def extract_apps(registry):
    gen_ts = parse_ts(registry.get("generated_at"))
    out = []
    for a in registry.get("apps", []):
        i18n = a.get("i18n") or a.get("locales") or {}
        dl = a.get("download", {}) or {}
        author = a.get("author", {}) or {}
        pub_raw = a.get("published_at") or ""
        upd_raw = a.get("updated_at") or ""
        pub_ts = real_ts(pub_raw, gen_ts)
        upd_ts = real_ts(upd_raw, gen_ts)
        # 本地化文案：app-builder.json 的 store.locales/i18n（zh-CN / zh / en / en-US / ja …）
        loc = {}
        for k, v in i18n.items():
            if not isinstance(v, dict):
                continue
            e = {"t": v.get("title") or "", "s": v.get("summary") or "",
                 "d": v.get("description") or ""}
            if any(e.values()):
                loc[k] = e
        out.append({
            "t": a.get("title", ""),
            "loc": loc,
            "s": a.get("summary", ""),
            "d": a.get("description", ""),
            "c": a.get("categories", []) or [],
            "au": author.get("display_name", ""),
            "gh": author.get("github", ""),
            "v": a.get("version", ""),
            "pub": disp_date(pub_raw, pub_ts),
            "upd": disp_date(upd_raw, upd_ts),
            "pubTs": pub_ts,
            "updTs": upd_ts,
            "lic": a.get("license", ""),
            "src": a.get("source_repo", ""),
            "pkg": dl.get("package", ""),
            "sz": dl.get("size", 0),
            "sc": a.get("share_code", ""),
            "p": [k for k, v in (a.get("permissions") or {}).items() if v],
            "icon": a.get("icon", ""),
            "shots": (a.get("screenshots") or [])[:4],
            "dep": a.get("depends", ""),
            "dl": dl.get("url", ""),
            "md5": dl.get("md5", ""),
            "sha256": dl.get("sha256", ""),
        })
    return out


def build_artifacts(registry):
    apps = extract_apps(registry)
    with open(APPS_DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(apps, f, ensure_ascii=False, separators=(",", ":"))
    with open(TEMPLATE_FILE, encoding="utf-8") as f:
        tpl = f.read()
    data_js = json.dumps(apps, ensure_ascii=False, separators=(",", ":"))
    data_js = data_js.replace("</", "<\\/")     # 防止字符串中的 </script> 截断
    html = tpl.replace("__DATA__", data_js).replace(
        "__GEN_AT__", registry.get("generated_at", ""))
    with open(INDEX_FILE, "w", encoding="utf-8") as f:
        f.write(html)
    return {"apps": len(apps), "index_bytes": len(html)}


def job_registry_refresh(job, _args):
    jlog(job, "正在拉取注册表: %s" % load_settings()["registry_url"])
    new = fetch_registry(use_cache=False)
    old = load_local_registry()
    diff = registry_diff(old, new)
    with open(REGISTRY_FILE, "w", encoding="utf-8") as f:
        json.dump(new, f, ensure_ascii=False, indent=1)
    jlog(job, "注册表已更新: %s -> %s" % (diff["local_generated_at"] or "(空)",
                                        diff["remote_generated_at"]))
    jlog(job, "新增 %d · 升级 %d · 信息更新 %d · 移除 %d" %
         (len(diff["added"]), len(diff["updated"]), len(diff.get("meta", [])),
          len(diff["removed"])))
    for a in diff["added"][:20]:
        jlog(job, "  [新增] %s %s" % (a["title"], a["version"]))
    for a in diff["updated"][:20]:
        jlog(job, "  [升级] %s %s -> %s" % (a["title"], a["old"], a["new"]))
    for a in diff.get("meta", [])[:20]:
        jlog(job, "  [信息] %s %s（版本未变）" % (a["title"], a["version"]))
    stats = build_artifacts(new)
    jlog(job, "网页已重建: %d 个应用" % stats["apps"])
    job["result"] = dict(diff, **stats)


def startup_registry_autorefresh():
    """服务端启动时后台自动刷新应用缓存（注册表快照 + 网页数据）。
    失败时保留本地缓存，不影响启动。"""
    try:
        new = fetch_registry(use_cache=False)
        with open(REGISTRY_FILE, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False, indent=1)
        stats = build_artifacts(new)
        print("[自动刷新] 应用缓存已更新：%d 个应用" % stats["apps"], flush=True)
    except Exception as exc:      # noqa: BLE001
        print("[自动刷新] 失败（保留本地缓存）: %s" % exc, flush=True)

# ---------------------------------------------------------------- DEB 下载


def deb_path(filename):
    name = os.path.basename(filename or "")
    if not name.endswith(".deb"):
        name += ".deb"
    return os.path.join(DEB_DIR, name), name


def ensure_deb(job, url, md5, filename):
    os.makedirs(DEB_DIR, exist_ok=True)
    path, name = deb_path(filename)
    if os.path.exists(path):
        if not md5 or file_md5(path) == md5.lower():
            jlog(job, "使用本地缓存: %s" % name)
            return path, name
        jlog(job, "本地缓存 md5 不符，重新下载")
        os.remove(path)
    jlog(job, "下载 %s" % url)
    req = urllib.request.Request(url, headers={"User-Agent": "cz-apps-server/1.0"})
    tmp = path + ".part"
    total = 0
    last_log = 0
    with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, "wb") as out:
        while True:
            chunk = resp.read(256 * 1024)
            if not chunk:
                break
            out.write(chunk)
            total += len(chunk)
            if total - last_log >= 5 * 1024 * 1024:
                last_log = total
                jlog(job, "  ... %.1f MB" % (total / 1e6))
    os.replace(tmp, path)
    jlog(job, "下载完成: %s (%.2f MB)" % (name, total / 1e6))
    if md5:
        actual = file_md5(path)
        if actual != md5.lower():
            os.remove(path)
            raise RuntimeError("md5 校验失败: 期望 %s 实际 %s" % (md5, actual))
        jlog(job, "md5 校验通过: %s" % actual)
    return path, name


def file_md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(256 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

# ---------------------------------------------------------------- 下载量（GitHub Release 资产计数）

# 商店 .deb 托管在 CardputerZero/packages 的滚动 release "apt-pool" 上，
# GitHub API 的 download_count 即下载量（新版 Release 网页 UI 不显示该计数）。
GH_RELEASE_URL = ("https://api.github.com/repos/CardputerZero/packages"
                  "/releases/tags/apt-pool")
GH_ASSETS_URL = ("https://api.github.com/repos/CardputerZero/packages"
                 "/releases/%d/assets?per_page=100&page=%d")
DOWNLOADS_TTL = 1800          # 缓存 30 分钟（未认证 GitHub API 限额 60 次/小时）


_GH_TOKEN_CACHE = {"token": None, "tried": False}


def _gh_headers():
    h = {"User-Agent": "cz-apps-server/2.1",
         "Accept": "application/vnd.github+json"}
    token = (load_settings().get("github_token")
             or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"))
    if not token and not _GH_TOKEN_CACHE["tried"]:
        # 未配置令牌时尝试复用本机 gh CLI 登录令牌（避免未认证 60 次/小时限流）
        _GH_TOKEN_CACHE["tried"] = True
        try:
            p = subprocess.run(["gh", "auth", "token"], stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True, timeout=5)
            if p.returncode == 0 and p.stdout.strip():
                _GH_TOKEN_CACHE["token"] = p.stdout.strip()
        except Exception:      # noqa: BLE001
            pass
    token = token or _GH_TOKEN_CACHE["token"]
    if token:
        h["Authorization"] = "Bearer " + token
    return h


def fetch_download_counts():
    """拉取 apt-pool 全部资产的下载计数 -> {文件名: 次数}。
    注意：GitHub 资产列表接口只接受 release id，需先按 tag 查 id。"""
    req = urllib.request.Request(GH_RELEASE_URL, headers=_gh_headers())
    with urllib.request.urlopen(req, timeout=30) as resp:
        release = json.loads(resp.read().decode("utf-8"))
    release_id = int(release["id"])
    counts = {}
    for page in range(1, 10):
        url = GH_ASSETS_URL % (release_id, page)
        req = urllib.request.Request(url, headers=_gh_headers())
        with urllib.request.urlopen(req, timeout=30) as resp:
            assets = json.loads(resp.read().decode("utf-8"))
        if not assets:
            break
        for a in assets:
            if isinstance(a, dict) and a.get("name"):
                counts[a["name"]] = int(a.get("download_count") or 0)
    return counts


def get_download_counts(refresh=False):
    """带磁盘缓存的下载量查询；网络失败时回退旧缓存。"""
    now = time.time()
    cached = None
    try:
        with open(DOWNLOADS_CACHE_FILE, encoding="utf-8") as f:
            cached = json.load(f)
    except Exception:      # noqa: BLE001
        cached = None
    fresh = (cached and cached.get("counts")
             and now - float(cached.get("fetched_at") or 0) < DOWNLOADS_TTL)
    if fresh and not refresh:
        return {"ok": True, "counts": cached["counts"],
                "fetched_at": cached.get("fetched_at", ""),
                "total": sum(cached["counts"].values()), "stale": False}
    try:
        counts = fetch_download_counts()
        data = {"counts": counts, "fetched_at": now}
        with open(DOWNLOADS_CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        return {"ok": True, "counts": counts, "fetched_at": now,
                "total": sum(counts.values()), "stale": False}
    except Exception as exc:      # noqa: BLE001
        if cached and cached.get("counts"):
            return {"ok": True, "counts": cached["counts"],
                    "fetched_at": cached.get("fetched_at", ""),
                    "total": sum(cached["counts"].values()), "stale": True,
                    "error": str(exc)}
        return {"ok": False, "error": str(exc)}

# ---------------------------------------------------------------- 安装任务


def resolve_adb():
    """解析 adb：设置值 > 环境变量 > PATH > 常见 SDK 安装位置自动探测。"""
    cand = load_settings().get("adb") or ""
    if cand and os.path.exists(cand):
        return cand
    found = shutil.which("adb")
    if found:
        return found
    home = os.path.expanduser("~")
    for p in (
        os.path.join(os.environ.get("ANDROID_HOME", ""),
                     "platform-tools", "adb"),
        os.path.join(os.environ.get("ANDROID_SDK_ROOT", ""),
                     "platform-tools", "adb"),
        os.path.join(home, "Android", "Sdk", "platform-tools", "adb"),
        os.path.join(home, "Library", "Android", "sdk", "platform-tools", "adb"),
        os.path.join(home, "AppData", "Local", "Android", "Sdk",
                     "platform-tools", "adb.exe"),
    ):
        if p and os.path.exists(p):
            return p
    return cand or "adb"


def job_download(job, args):
    url, md5, filename = args["url"], args.get("md5", ""), args.get("filename", "")
    if not url:
        raise RuntimeError("缺少下载地址 url")
    path, name = ensure_deb(job, url, md5, filename)
    job["result"] = {"file": name, "size": os.path.getsize(path)}


def job_install_adb(job, args):
    adb = resolve_adb()
    serial = (args.get("serial") or "").strip()
    sel = ["-s", serial] if serial else []
    path, name = ensure_deb(job, args["url"], args.get("md5", ""),
                            args.get("filename", ""))
    jlog(job, "== ADB 推送安装 %s -> %s ==" % (name, serial or "(默认设备)"))
    rc = run_cmd(job, [adb] + sel + ["push", path, "/tmp/" + name])
    if rc != 0:
        raise RuntimeError("adb push 失败（设备是否已连接？）")
    sh = ("DEBIAN_FRONTEND=noninteractive sh -c 'dpkg -i /tmp/%s || "
          "(apt-get install -f -y && dpkg -i /tmp/%s)'" % (name, name))
    rc = run_cmd(job, [adb] + sel + ["shell", sh])
    job["result"] = {"rc": rc, "file": name}
    if rc != 0:
        raise RuntimeError("安装失败，请查看日志（可能是依赖缺失或设备未连接）")
    jlog(job, "== 安装完成 ==")


def job_install_ssh(job, args):
    if not shutil.which("sshpass"):
        raise RuntimeError("未找到 sshpass，请先安装: sudo apt install sshpass")
    cfg = load_settings()
    if not cfg["ssh_host"] or not cfg["ssh_user"]:
        raise RuntimeError("未配置 SSH 地址/用户名：请在「设备与部署」面板的 "
                           "SSH 连接设置中填写并保存")
    path, name = ensure_deb(job, args["url"], args.get("md5", ""),
                            args.get("filename", ""))
    host = "%s@%s" % (cfg["ssh_user"], cfg["ssh_host"])
    jlog(job, "== SSH 安装 %s -> %s ==" % (name, host))
    ssh_opts = ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                "-o", "ConnectTimeout=10"]
    rc = run_cmd(job, ["sshpass", "-p", cfg["ssh_pass"], "scp"] + ssh_opts +
                 [path, "%s:/tmp/%s" % (host, name)])
    if rc != 0:
        raise RuntimeError("scp 推送失败（SSH 地址/密码是否正确？可在 SSH 连接设置中修改）")
    remote = ("echo %s | sudo -S env DEBIAN_FRONTEND=noninteractive sh -c "
              "'dpkg -i /tmp/%s || (apt-get install -f -y && dpkg -i /tmp/%s)'"
              % (cfg["ssh_pass"], name, name))
    rc = run_cmd(job, ["sshpass", "-p", cfg["ssh_pass"], "ssh"] + ssh_opts + [host, remote])
    job["result"] = {"rc": rc, "file": name, "target": host}
    if rc != 0:
        raise RuntimeError("SSH 安装失败（退出码 %d），请查看日志" % rc)
    jlog(job, "== 安装完成 ==")

# ---------------------------------------------------------------- HTTP 服务


class Handler(BaseHTTPRequestHandler):
    server_version = "cz-apps/1.1.0"

    def log_message(self, fmt, *args):     # 静默访问日志
        pass

    # ---- 基础输出 ----
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        # 允许 file:// / DSH 预览（blob: 沙箱）等跨源页面调用本机 API
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        self.wfile.write(data)

    def do_OPTIONS(self):   # noqa: N802  跨域预检
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:      # noqa: BLE001
            return {}

    # ---- GET ----
    def do_GET(self):       # noqa: N802
        try:
            self.route_get()
        except Exception as exc:      # noqa: BLE001
            self._json({"ok": False, "error": str(exc)}, 500)

    def route_get(self):
        url = urlsplit(self.path)
        path = url.path
        if path in ("/", "/index.html"):
            with open(INDEX_FILE, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
            return
        if path == "/api/status":
            self.api_status()
            return
        if path == "/api/adb/devices":
            self.api_adb_devices()
            return
        if path == "/api/registry/check":
            self.api_registry_check()
            return
        if path == "/api/downloads":
            self._json(get_download_counts(
                refresh=parse_qs(url.query).get("refresh", ["0"])[0] == "1"))
            return
        if path == "/api/settings":
            s = load_settings()
            self._json(dict({"ok": True}, **{k: s[k] for k in _SETTINGS_KEYS},
                            favorites=s.get("favorites", [])))
            return
        if path == "/api/favorites":
            self._json({"ok": True, "codes": load_settings().get("favorites", [])})
            return
        if path.startswith("/api/job/"):
            job_id = path[len("/api/job/"):]
            since = int(parse_qs(url.query).get("since", ["0"])[0])
            with JOBS_LOCK:
                job = JOBS.get(job_id)
            if not job:
                self._json({"ok": False, "error": "任务不存在"}, 404)
                return
            self._json({"ok": True, "id": job["id"], "kind": job["kind"],
                        "status": job["status"], "lines": job["log"][since:],
                        "next": len(job["log"]), "result": job["result"],
                        "error": job.get("error", "")})
            return
        if path == "/api/debs":
            os.makedirs(DEB_DIR, exist_ok=True)
            items = sorted(
                ({"file": n, "size": os.path.getsize(os.path.join(DEB_DIR, n))}
                 for n in os.listdir(DEB_DIR) if n.endswith(".deb")),
                key=lambda x: x["file"])
            self._json({"ok": True, "debs": items})
            return
        self.serve_static(path)

    def serve_static(self, path):
        rel = path.lstrip("/")
        full = os.path.normpath(os.path.join(BASE, rel))
        if not full.startswith(BASE + os.sep) or not os.path.isfile(full):
            self._json({"ok": False, "error": "not found"}, 404)
            return
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        with open(full, "rb") as f:
            self._send(200, f.read(), ctype)

    # ---- POST ----
    def do_POST(self):      # noqa: N802
        try:
            self.route_post()
        except Exception as exc:      # noqa: BLE001
            self._json({"ok": False, "error": str(exc)}, 500)

    def route_post(self):
        path = urlsplit(self.path).path
        body = self._read_body()
        if path == "/api/registry/refresh":
            job_id = start_job("registry-refresh", job_registry_refresh, body)
            self._json({"ok": True, "job_id": job_id})
            return
        if path == "/api/deb/download":
            job_id = start_job("deb-download", job_download, body)
            self._json({"ok": True, "job_id": job_id})
            return
        if path == "/api/deb/clear":
            os.makedirs(DEB_DIR, exist_ok=True)
            removed, freed = 0, 0
            for n in os.listdir(DEB_DIR):
                if n.endswith(".deb") or n.endswith(".part"):
                    p = os.path.join(DEB_DIR, n)
                    try:
                        freed += os.path.getsize(p)
                        os.remove(p)
                        removed += 1
                    except OSError:
                        pass
            self._json({"ok": True, "removed": removed, "freed_bytes": freed})
            return
        if path == "/api/install/adb":
            job_id = start_job("install-adb", job_install_adb, body)
            self._json({"ok": True, "job_id": job_id})
            return
        if path == "/api/install/ssh":
            job_id = start_job("install-ssh", job_install_ssh, body)
            self._json({"ok": True, "job_id": job_id})
            return
        if path == "/api/settings":
            host = (body.get("ssh_host") or "").strip()
            user = (body.get("ssh_user") or "").strip()
            reg = (body.get("registry_url") or "").strip()
            if not host or not user:
                self._json({"ok": False, "error": "SSH 地址与用户名不能为空"}, 200)
                return
            if reg and not reg.startswith(("http://", "https://")):
                self._json({"ok": False, "error": "注册表地址需以 http(s):// 开头"}, 200)
                return
            saved = save_settings(body)
            self._json(dict({"ok": True},
                            **{k: saved[k] for k in _SETTINGS_KEYS}))
            return
        if path == "/api/ssh/test":
            self.api_ssh_test(body)
            return
        if path == "/api/favorites":
            self.api_favorites(body)
            return
        self._json({"ok": False, "error": "unknown api"}, 404)

    def api_favorites(self, body):
        """收藏夹：仅保存分享码（share_code），持久化在 settings.json。"""
        code = (body.get("share_code") or "").strip().upper()
        action = body.get("action") or "toggle"
        if not code or not code.isalnum() or len(code) > 8:
            self._json({"ok": False, "error": "无效的分享码"}, 200)
            return
        cur = list(load_settings().get("favorites", []))
        if action == "add":
            if code not in cur:
                cur.append(code)
        elif action == "remove":
            cur = [c for c in cur if c != code]
        else:                       # toggle
            cur = [c for c in cur if c != code] if code in cur else cur + [code]
        saved = save_settings({"favorites": cur})
        self._json({"ok": True, "codes": saved["favorites"],
                    "favorited": code in saved["favorites"]})

    def api_ssh_test(self, body):
        """快速 SSH 连通性测试（同步，超时 15s）。body 可临时指定 host/user/pass。"""
        if not shutil.which("sshpass"):
            self._json({"ok": False, "error": "未找到 sshpass，请先安装"}, 200)
            return
        cfg = load_settings()
        for k in ("ssh_host", "ssh_user", "ssh_pass"):
            if isinstance(body.get(k), str) and body[k]:
                cfg[k] = body[k]
        if not cfg["ssh_host"] or not cfg["ssh_user"]:
            self._json({"ok": False, "error": "SSH 地址/用户名未配置"}, 200)
            return
        host = "%s@%s" % (cfg["ssh_user"], cfg["ssh_host"])
        cmd = ["sshpass", "-p", cfg["ssh_pass"], "ssh",
               "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
               "-o", "ConnectTimeout=8", "-o", "BatchMode=no", host,
               "echo CZ_SSH_OK && hostname && uname -m"]
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace", timeout=15)
        except subprocess.TimeoutExpired:
            self._json({"ok": False, "error": "连接超时（15s）", "target": host}, 200)
            return
        out = (p.stdout or "").strip()
        self._json({"ok": p.returncode == 0 and "CZ_SSH_OK" in out,
                    "target": host, "exit": p.returncode, "output": out})

    # ---- API 实现 ----
    def api_status(self):
        try:
            reg = load_local_registry()
            gen_at = reg.get("generated_at", "")
        except Exception:      # noqa: BLE001
            gen_at = ""
        os.makedirs(DEB_DIR, exist_ok=True)
        debs = [n for n in os.listdir(DEB_DIR) if n.endswith(".deb")]
        cfg = load_settings()
        self._json({
            "ok": True,
            "registry_url": cfg["registry_url"],
            "registry_generated_at": gen_at,
            "adb": resolve_adb(),
            "adb_exists": os.path.exists(resolve_adb()) or bool(shutil.which("adb")),
            "ssh_target": "%s@%s" % (cfg["ssh_user"] or "?", cfg["ssh_host"] or "?"),
            "deb_cache": {"count": len(debs),
                          "bytes": sum(os.path.getsize(os.path.join(DEB_DIR, n))
                                       for n in debs)},
            "template": os.path.basename(TEMPLATE_FILE),
        })

    def api_adb_devices(self):
        adb = resolve_adb()
        cmd = [adb, "devices", "-l"]
        try:
            p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace", timeout=20)
        except FileNotFoundError:
            self._json({"ok": False, "error": "找不到 adb：%s" % adb}, 200)
            return
        devices = []
        for line in p.stdout.splitlines():
            line = line.strip()
            if (not line or line.startswith("List of devices") or
                    line.startswith("*")):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            info = {"serial": parts[0], "state": parts[1], "model": "",
                    "product": ""}
            for tok in parts[2:]:
                if tok.startswith("model:"):
                    info["model"] = tok[6:]
                elif tok.startswith("product:"):
                    info["product"] = tok[8:]
            devices.append(info)
        self._json({"ok": True, "devices": devices, "raw": p.stdout,
                    "adb": adb, "exit": p.returncode})

    def api_registry_check(self):
        try:
            remote = fetch_registry()
        except Exception as exc:      # noqa: BLE001
            self._json({"ok": False, "error": "拉取注册表失败: %s" % exc}, 200)
            return
        diff = registry_diff(load_local_registry(), remote)
        diff["ok"] = True
        self._json(diff)

# ---------------------------------------------------------------- 入口


def handle_port_in_use(args, url):
    """端口被占用：若是本服务器已在运行则直接复用（打开页面后退出），
    否则给出明确的排查提示。"""
    probe = url + "api/status"
    try:
        with urllib.request.urlopen(probe, timeout=3) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        ours = info.get("ok") and "registry_url" in info and "deb_cache" in info
    except Exception:      # noqa: BLE001
        ours = False
    if ours:
        print("服务器已在运行: %s （直接复用）" % url)
        if args.open:
            open_browser(url)
        return
    print("错误: 端口 %d 已被其他进程占用 [Errno 98]" % args.port)
    print("排查: ")
    print("  1) 查看占用者:  ss -ltnp | grep :%d   或   fuser -v %d/tcp" % (args.port, args.port))
    print("  2) 结束占用者:  fuser -k %d/tcp" % args.port)
    print("  3) 或换端口:    python3 server.py --port 11021 --open")
    raise SystemExit(1)


def open_browser(url):
    opener = shutil.which("xdg-open") or shutil.which("open")
    if opener:
        subprocess.Popen([opener, url],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        print("  (未找到 xdg-open，请手动打开: %s)" % url)


def main():
    ap = argparse.ArgumentParser(description="Cardputer Zero 商店目录轻型服务器")
    ap.add_argument("--port", type=int, default=11020)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--open", action="store_true", help="启动后自动打开页面")
    ap.add_argument("--build", action="store_true",
                    help="仅重建 apps_data.json / index.html 后退出")
    args = ap.parse_args()

    if not os.path.exists(REGISTRY_FILE):
        print("本地无注册表快照，正在从 %s 拉取…" % load_settings()["registry_url"])
        try:
            remote = fetch_registry(use_cache=False)
            with open(REGISTRY_FILE, "w", encoding="utf-8") as f:
                json.dump(remote, f, ensure_ascii=False, indent=1)
        except Exception as exc:      # noqa: BLE001
            raise SystemExit("无法获取注册表: %s（请检查网络，或手动放置 registry.json）"
                             % exc)
    stats = build_artifacts(load_local_registry())
    if args.build:
        print("已重建: %d 个应用 -> %s" % (stats["apps"], INDEX_FILE))
        return

    url = "http://%s:%d/" % (args.host, args.port)
    try:
        server = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        if exc.errno == 98:      # Address already in use
            handle_port_in_use(args, url)
            return
        raise
    cfg = load_settings()
    print("Cardputer Zero 商店目录服务器: %s" % url)
    print("  注册表: %s" % cfg["registry_url"])
    print("  ADB   : %s" % resolve_adb())
    print("  SSH   : %s@%s（可在网页「设备与部署」面板修改，持久化到 settings.json）"
          % (cfg["ssh_user"] or "?", cfg["ssh_host"] or "?"))
    if args.open:
        open_browser(url)
    threading.Thread(target=startup_registry_autorefresh,
                     daemon=True).start()      # 启动时后台自动刷新应用缓存
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
        server.server_close()


if __name__ == "__main__":
    main()
