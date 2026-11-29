"""应用内自动更新。

流程：读取服务器上的版本清单（record-toolbox-version.json）→ 比较版本号 →
下载 zip 并校验大小/sha256 → 解压到 data_dir/update/staging →
生成 updater 批处理（等待当前进程退出 → robocopy 覆盖安装目录 → 重新启动）。

下载安装全程在后台线程执行，`apply()` 立即返回；前端轮询 `STATE`（HTTP 接口
`update.state`）展示下载进度。只有在 PyInstaller 打包后的 exe 里才会真正执行
替换；源码运行时返回错误提示。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zipfile

from . import paths

log = logging.getLogger("record_toolbox.update")

DEFAULT_MANIFEST_URL = "https://qipaclub.top/wechat-shots-app/record-toolbox-version.json"

# 供前端轮询的下载/安装状态（api.py 的 update.state 直接返回该字典）。
# 注意：键集合固定不变（仅在原键上赋值），这样 HTTP 线程读取时不需要额外拷贝。
STATE: dict = {
    "phase": "idle",       # idle|checking|downloading|verifying|extracting|restarting|error|up_to_date
    "percent": 0,          # 0..100；总大小未知时为 None（前端显示不确定进度）
    "downloaded": 0,       # 已下载字节
    "total": 0,            # 预期总字节（0 表示未知）
    "version": "",         # 目标版本号
    "message": "",         # 当前中文进度文案
    "error": "",           # phase=error 时的中文错误信息
}

# 这些阶段表示已有更新任务在跑：并发调用 apply 时直接拒绝，避免两个线程同时下载/替换。
_ACTIVE_PHASES = ("checking", "downloading", "verifying", "extracting", "restarting")

_DOWNLOAD_CHUNK = 64 * 1024
_RESTART_DELAY = 1.5

# ---- 测试钩子（正常运行不需要设置）------------------------------------------
# 源码模式下没有真实安装目录；测试用 _INSTALL_ROOT_OVERRIDE 指向临时目录。
_INSTALL_ROOT_OVERRIDE: str | None = None
# 替换 os._exit(0)，测试用它避免真的结束自己的进程。
_EXIT_HOOK = None

_lock = threading.Lock()
_worker: threading.Thread | None = None


def _set_state(
    phase: str,
    percent: int | None = 0,
    message: str = "",
    *,
    downloaded: int | None = None,
    total: int | None = None,
    version: str | None = None,
    error: str | None = None,
) -> None:
    """更新进度状态；只允许写 STATE 里已有的键。"""
    STATE["phase"] = phase
    STATE["percent"] = None if percent is None else max(0, min(100, int(percent)))
    STATE["message"] = message
    if downloaded is not None:
        STATE["downloaded"] = int(downloaded)
    if total is not None:
        STATE["total"] = int(total)
    if version is not None:
        STATE["version"] = str(version)
    STATE["error"] = error if error is not None else (message if phase == "error" else "")


def _reset_state() -> None:
    """清空进度（内部 / 测试用）。"""
    _set_state("idle", 0, "", downloaded=0, total=0, version="", error="")


def _version_tuple(version: str) -> tuple:
    parts = [int(x) for x in re.findall(r"\d+", version or "")[:4]]
    while len(parts) < 4:
        parts.append(0)
    return tuple(parts)


def _manifest_url(manifest_url: str | None = None) -> str:
    return manifest_url or os.environ.get("RTB_MANIFEST_URL") or DEFAULT_MANIFEST_URL


def _fetch_json(url: str, timeout: float = 8.0) -> dict:
    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"RecordToolbox/{paths.VERSION}", "Cache-Control": "no-cache"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def check(manifest_url: str | None = None, timeout: float = 8.0) -> dict:
    """检查是否有新版本。网络失败时返回 ok=False（前端静默处理）。"""
    url = _manifest_url(manifest_url)
    try:
        info = _fetch_json(url, timeout)
    except Exception as exc:  # noqa: BLE001
        log.info("检查更新失败：%s", exc)
        return {"ok": False, "error": "检查更新失败，请稍后再试", "detail": str(exc)}
    latest = str(info.get("version") or "").strip()
    if not latest:
        return {"ok": False, "error": "版本清单格式不正确"}
    has_update = _version_tuple(latest) > _version_tuple(paths.VERSION)
    return {
        "ok": True,
        "currentVersion": paths.VERSION,
        "hasUpdate": has_update,
        "latest": {
            "version": latest,
            "notes": info.get("notes") or [],
            "size": int(info.get("size") or 0),
            "sha256": str(info.get("sha256") or "").lower(),
            "zip": str(info.get("zip") or ""),
            "publishedAt": str(info.get("publishedAt") or ""),
        },
    }


def _download(
    url: str,
    target: str,
    expected_size: int = 0,
    expected_sha256: str = "",
    version: str = "",
) -> dict:
    """流式下载 zip：按 64KB 分块边写文件边算 sha256，同时更新 STATE 进度。

    返回 {downloaded, total, sha256}；大小不符时抛中文 RuntimeError。
    sha256 的比对放在调用方（见 _apply_worker 的 verifying 阶段）。
    """
    request = urllib.request.Request(
        url, headers={"User-Agent": f"RecordToolbox/{paths.VERSION}"}
    )
    digest = hashlib.sha256()
    got = 0
    # total 优先取 manifest.size，其次 Content-Length；都没有时 percent 用 None。
    total = int(expected_size or 0)
    _set_state(
        "downloading",
        None if not total else 0,
        "正在下载新版本…",
        downloaded=0,
        total=total,
        version=version,
    )
    with urllib.request.urlopen(request, timeout=60) as response, open(target, "wb") as fh:
        if not total:
            total = int(response.headers.get("Content-Length") or 0)
            _set_state(
                "downloading",
                None if not total else 0,
                "正在下载新版本…",
                total=total,
                version=version,
            )
        while True:
            chunk = response.read(_DOWNLOAD_CHUNK)
            if not chunk:
                break
            fh.write(chunk)
            digest.update(chunk)
            got += len(chunk)
            percent = min(99, int(got * 100 / total)) if total else None
            _set_state(
                "downloading",
                percent,
                "正在下载新版本…",
                downloaded=got,
                total=total,
                version=version,
            )
    if not total:
        total = got
    if expected_size and got != expected_size:
        raise RuntimeError(f"下载大小不符（{got}/{expected_size}），请稍后重试")
    return {"downloaded": got, "total": total, "sha256": digest.hexdigest()}


def _install_root() -> str:
    """当前安装目录（exe 所在目录）；源码运行返回空字符串。"""
    if _INSTALL_ROOT_OVERRIDE:
        return os.path.abspath(_INSTALL_ROOT_OVERRIDE)
    if not paths.is_frozen():
        return ""
    return os.path.dirname(os.path.abspath(sys.executable))


def _extract_staging(zip_path: str, dest: str) -> str:
    if os.path.isdir(dest):
        shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest, exist_ok=True)
    _set_state("extracting", 100, "正在替换文件…")
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(dest)
    exe_name = os.path.basename(sys.executable)
    # zip 顶层通常是「笔录工具箱/」目录，找出真正包含主程序的目录
    subdirs = []
    for entry in os.listdir(dest):
        candidate = os.path.join(dest, entry)
        if os.path.isdir(candidate):
            if os.path.isfile(os.path.join(candidate, exe_name)):
                return candidate
            subdirs.append(candidate)
    if os.path.isfile(os.path.join(dest, exe_name)):
        return dest
    # 兼容主程序名与当前进程名不一致的情况（测试 / 改名）：找顶层目录里的 .exe
    for candidate in subdirs + [dest]:
        try:
            names = os.listdir(candidate)
        except OSError:
            continue
        for name in names:
            if name.lower().endswith(".exe") and os.path.isfile(os.path.join(candidate, name)):
                return candidate
    raise RuntimeError("新版本包里没有找到主程序")


def _write_updater(staging_root: str, install_root: str, pid: int) -> str:
    """生成 PowerShell 更新脚本（UTF-8 BOM，中文路径不依赖控制台代码页）。"""
    update_dir = os.path.join(paths.data_dir(), "update")
    os.makedirs(update_dir, exist_ok=True)
    script_path = os.path.join(update_dir, "apply-update.ps1")
    launcher = os.path.join(install_root, os.path.basename(sys.executable))

    def quote(text: str) -> str:
        return text.replace("'", "''")

    script = f"""# RecordToolbox auto-update script (generated by the app, safe to delete)
$ErrorActionPreference = 'Stop'
$src = '{quote(staging_root)}'
$dst = '{quote(install_root)}'
$exe = '{quote(launcher)}'
$log = Join-Path (Split-Path -Parent $PSCommandPath) 'update.log'

function Write-UpdateLog([string]$message) {{
  # 逐阶段记录，方便排查（用 -Append，避免覆盖上一次结果）
  "$(Get-Date -Format s) $message" | Out-File -FilePath $log -Encoding utf8 -Append
}}

Write-UpdateLog "start pid={pid} src=$src dst=$dst exe=$exe"
Start-Sleep -Seconds 2
Write-UpdateLog "waiting for old process to exit"
$tries = 0
while ($true) {{
  $proc = Get-Process -Id {pid} -ErrorAction SilentlyContinue
  if (-not $proc) {{ break }}
  $tries++
  if ($tries -gt 150) {{ Write-UpdateLog "old process still alive after 120s, giving up"; exit 1 }}
  Start-Sleep -Milliseconds 800
}}
Write-UpdateLog "old process exited, copying files"
Start-Sleep -Milliseconds 600
$copied = $false
for ($attempt = 1; $attempt -le 3; $attempt++) {{
  robocopy $src $dst /E /R:3 /W:1 /NFL /NDL /NJH /NJS | Out-Null
  if ($LASTEXITCODE -lt 8) {{ $copied = $true; break }}
  Write-UpdateLog ("copy failed (attempt " + $attempt + ", robocopy exit " + $LASTEXITCODE + ")")
  Start-Sleep -Seconds 2
}}
if (-not $copied) {{
  Write-UpdateLog "update failed: copy failed after retries"
  exit 1
}}
if (-not (Test-Path -LiteralPath $exe)) {{
  Write-UpdateLog ("update failed: launcher missing after copy: " + $exe)
  exit 1
}}
Write-UpdateLog "copy done, restarting exe"
$started = $false
for ($attempt = 1; $attempt -le 3; $attempt++) {{
  try {{
    $proc = Start-Process -FilePath $exe -WorkingDirectory $dst -PassThru -ErrorAction Stop
    Write-UpdateLog ("restarted pid=" + $proc.Id + " (attempt " + $attempt + ")")
    $started = $true
    break
  }} catch {{
    Write-UpdateLog ("restart failed (attempt " + $attempt + "): " + $_)
    Start-Sleep -Seconds 2
  }}
}}
if (-not $started) {{
  Write-UpdateLog "update failed: restart failed after retries"
  exit 1
}}
"ok $(Get-Date -Format s)" | Out-File -FilePath $log -Encoding utf8 -Append
"""
    with open(script_path, "w", encoding="utf-8-sig", newline="\r\n") as fh:
        fh.write(script)
    return script_path


def _launch_updater(script_path: str, update_dir: str) -> None:
    """启动 PowerShell 更新脚本（等旧进程退出后覆盖文件并重启 exe）。"""
    # 注意：不要用 DETACHED_PROCESS——实测 powershell.exe 在无控制台模式下
    # 会直接退出、根本不执行 -File 脚本（自动更新静默失效）。CREATE_NO_WINDOW
    # 既能让控制台程序隐藏运行，又能在主进程退出后继续执行。
    flags = 0
    if os.name == "nt":
        flags = 0x08000000  # CREATE_NO_WINDOW
    subprocess.Popen(  # noqa: S603
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            script_path,
        ],
        cwd=update_dir,
        creationflags=flags,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
    )


def _exit_process() -> None:
    hook = _EXIT_HOOK
    if hook is not None:
        hook()
        return
    os._exit(0)


def _schedule_exit(delay: float | None = None) -> threading.Timer:
    """给更新脚本留出启动时间后退出旧进程（单独函数便于测试替换）。"""
    timer = threading.Timer(_RESTART_DELAY if delay is None else delay, _exit_process)
    timer.daemon = True
    timer.start()
    return timer


def _friendly_error(exc: BaseException) -> str:
    """把后台线程异常翻译成面向用户的中文错误。"""
    if isinstance(exc, RuntimeError):
        return str(exc) or "更新失败，请稍后重试"
    if isinstance(exc, urllib.error.HTTPError):
        return f"下载新版本失败（服务器返回 {exc.code}），请稍后重试"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", "") or exc
        return f"下载新版本失败：{reason}，请检查网络后重试"
    if isinstance(exc, zipfile.BadZipFile):
        return "更新包已损坏，请稍后重试"
    if isinstance(exc, TimeoutError):
        return "下载新版本超时，请检查网络后重试"
    if isinstance(exc, OSError):
        return f"下载新版本失败：{exc}，请稍后重试"
    return f"更新失败：{exc}，请稍后重试"


def _apply_worker(latest: dict, zip_url: str, install_root: str) -> None:
    """后台执行：下载 → 校验 → 解压 → 写 ps1 → 启动更新脚本 → 退出旧进程。

    任何异常都转成 phase=error，绝不向外抛（线程异常会静默丢失）。
    """
    global _worker
    version = str(latest.get("version") or "")
    update_dir = os.path.join(paths.data_dir(), "update")
    zip_path = os.path.join(update_dir, f"toolbox-{version}.zip")
    try:
        os.makedirs(update_dir, exist_ok=True)
        info = _download(
            zip_url,
            zip_path,
            latest.get("size") or 0,
            latest.get("sha256") or "",
            version,
        )
        expected_sha256 = str(latest.get("sha256") or "").lower()
        _set_state(
            "verifying",
            100,
            "正在校验文件…",
            downloaded=info["downloaded"],
            total=info["total"],
            version=version,
        )
        if expected_sha256 and info["sha256"] != expected_sha256:
            raise RuntimeError("新版本文件校验失败（sha256 不一致），请稍后重试")
        staging = _extract_staging(zip_path, os.path.join(update_dir, "staging"))
        _set_state("extracting", 100, "正在替换文件…", version=version)
        script_path = _write_updater(staging, install_root, os.getpid())
        _launch_updater(script_path, update_dir)
        log.info("已启动更新脚本 %s，当前进程即将退出", script_path)
        _set_state("restarting", 100, "正在重启，请稍候…", version=version)
        _schedule_exit()
    except Exception as exc:  # noqa: BLE001 - 后台线程必须兜住所有异常
        log.warning("自动更新失败：%s", exc)
        message = _friendly_error(exc)
        percent = STATE.get("percent")
        _set_state(
            "error",
            0 if percent is None else percent,
            message,
            error=message,
        )
    finally:
        with _lock:
            _worker = None


def apply(manifest_url: str | None = None) -> dict:
    """检查更新并在后台下载安装；立即返回，进度通过 STATE / update.state 查询。"""
    global _worker
    install_root = _install_root()
    if not install_root:
        return {"ok": False, "error": "开发模式（源码运行）不支持自动更新，请使用打包后的版本"}

    with _lock:
        if STATE.get("phase") in _ACTIVE_PHASES:
            return {"ok": False, "error": "正在更新中，请稍候"}
        # 先占位，避免检查清单期间另一个请求又发起一次更新。
        _set_state("checking", 0, "正在检查版本…")

    try:
        checked = check(manifest_url)
    except Exception as exc:  # noqa: BLE001 - check() 自身不抛，防御性兜底
        checked = {"ok": False, "error": f"检查更新失败：{exc}"}
    if not checked.get("ok"):
        message = checked.get("error") or "检查更新失败"
        _set_state("error", 0, message, error=message)
        return {"ok": False, "error": message}
    if not checked.get("hasUpdate"):
        _set_state("up_to_date", 100, "当前已是最新版本", version="")
        return {"ok": True, "upToDate": True, "currentVersion": paths.VERSION}

    latest = checked["latest"]
    zip_url = latest.get("zip") or ""
    if not zip_url.startswith(("http://", "https://")):
        message = "版本清单里的下载地址无效"
        _set_state("error", 0, message, error=message)
        return {"ok": False, "error": message}

    version = str(latest.get("version") or "")
    total = int(latest.get("size") or 0)
    worker = threading.Thread(
        target=_apply_worker,
        args=(latest, zip_url, install_root),
        name="record-toolbox-update",
        daemon=True,
    )
    with _lock:
        _worker = worker
        _set_state(
            "downloading",
            None if not total else 0,
            "正在下载新版本…",
            downloaded=0,
            total=total,
            version=version,
        )
        worker.start()
    return {"ok": True, "phase": "downloading", "version": version, "total": total}
