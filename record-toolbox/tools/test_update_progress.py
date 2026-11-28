"""tools/test_update_progress.py —— 「立即更新」下载进度条的后端自动化测试。

纯 python、零第三方依赖，可独立运行：

    python tools/test_update_progress.py

测试内容（不 os._exit、不启动真实 powershell / 不弹窗）：
  * update.check 的返回契约保持不变；
  * update.apply 立即返回 {ok, phase:"downloading", version, total}，不再阻塞；
  * 本地 http.server 提供假 manifest + 约 2.4MB 假 zip（sha256 正确），
    阶段依次经历 downloading → verifying → extracting → restarting；
  * percent 单调不减、最终 100，downloaded/total 等于包大小；
  * 更新进行中再次 apply 返回「正在更新中，请稍候」；
  * 源码模式拒绝自动更新的文案保持不变；
  * sha256 不符时 phase="error"、error 为中文可读信息；
  * 清单无 size 时 total 回退 Content-Length（percent 未知时为 null）。

测试通过模块级钩子注入安装目录 / 退出函数 / 假启动函数：
_INSTALL_ROOT_OVERRIDE、_EXIT_HOOK、_RESTART_DELAY、_launch_updater。
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 隔离用户数据目录（update 会往 %LOCALAPPDATA%\RecordToolbox\update 写文件）。
# 必须在 import app.* 之前设置 LOCALAPPDATA。
_TMP_ROOT = tempfile.mkdtemp(prefix="rtb-update-progress-")
os.environ["LOCALAPPDATA"] = os.path.join(_TMP_ROOT, "localappdata")
os.makedirs(os.environ["LOCALAPPDATA"], exist_ok=True)

import app.api as api_module  # noqa: E402
import app.paths as paths  # noqa: E402
import app.update as update  # noqa: E402

CHECK_PASS = 0
CHECK_FAIL = 0
FAILURES: list[str] = []

TARGET_VERSION = "9.9.9"
STATE_FIELDS = {"phase", "percent", "downloaded", "total", "version", "message", "error"}
DOWNLOAD_PHASES = ("downloading", "verifying", "extracting", "restarting")


# --------------------------------------------------------------------------- 断言
def check(name: str, condition: bool, detail: object = "") -> None:
    global CHECK_PASS, CHECK_FAIL
    if condition:
        CHECK_PASS += 1
        print(f"PASS  {name}")
    else:
        CHECK_FAIL += 1
        message = f"{name}（实际={detail!r}）" if detail != "" else name
        FAILURES.append(message)
        print(f"FAIL  {message}")


def check_eq(name: str, actual: object, expected: object) -> None:
    check(name, actual == expected, f"{actual!r} != {expected!r}")


def check_cn(name: str, text: object) -> None:
    value = str(text or "")
    has_cn = any("\u4e00" <= ch <= "\u9fff" for ch in value)
    check(name, bool(value) and has_cn, value)


# --------------------------------------------------------------------------- 状态钩子
_orig_set_state = update._set_state
_orig_launch = update._launch_updater
_orig_exit_hook = update._EXIT_HOOK
_orig_install_override = update._INSTALL_ROOT_OVERRIDE
_orig_restart_delay = update._RESTART_DELAY

_phase_log: list[str] = []
_state_log: list[tuple[str, object]] = []
launched_scripts: list[str] = []
exit_calls: list[float] = []


def _recording_set_state(phase, percent=0, message="", **kwargs):
    _orig_set_state(phase, percent, message, **kwargs)
    if not _phase_log or _phase_log[-1] != phase:
        _phase_log.append(phase)
    _state_log.append((phase, update.STATE.get("percent")))


def reset_flow() -> None:
    update._reset_state()
    _phase_log.clear()
    _state_log.clear()
    launched_scripts.clear()
    exit_calls.clear()


def setup_hooks(install_root: str) -> None:
    update._INSTALL_ROOT_OVERRIDE = install_root
    update._EXIT_HOOK = lambda: exit_calls.append(time.time())
    update._RESTART_DELAY = 0.05
    update._launch_updater = lambda script_path, update_dir: launched_scripts.append(script_path)


def restore_hooks() -> None:
    update._set_state = _orig_set_state
    update._launch_updater = _orig_launch
    # 关键：不要把 _EXIT_HOOK 还原成 None。最后一个用例排定的退出定时器可能在
    # 测试函数返回后才触发，那时若钩子为 None 会调用真实 os._exit(0) 杀掉测试
    # 进程（退出码 0，但 stdout 缓冲区丢失，看不到任何 PASS 行）。
    update._EXIT_HOOK = lambda: None
    update._INSTALL_ROOT_OVERRIDE = _orig_install_override
    update._RESTART_DELAY = _orig_restart_delay


# --------------------------------------------------------------------------- 假更新服务器
def make_fake_zip() -> bytes:
    """约 2.4MB 的假安装包：顶层「笔录工具箱/」目录 + exe + 随机数据。"""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("笔录工具箱/笔录工具箱.exe", b"MZ" + os.urandom(4096))
        archive.writestr("笔录工具箱/README.txt", "测试更新包\n".encode("utf-8"))
        archive.writestr("笔录工具箱/payload.bin", os.urandom(2_400_000))
    return buffer.getvalue()


def make_manifest(port: int, zip_bytes: bytes, *, sha256: str | None = None,
                  size: int | None = None) -> bytes:
    data = {
        "version": TARGET_VERSION,
        "notes": ["新增下载进度条，更新过程可见", "修复若干小问题"],
        "size": len(zip_bytes) if size is None else size,
        "sha256": sha256 if sha256 is not None else hashlib.sha256(zip_bytes).hexdigest(),
        "zip": f"http://127.0.0.1:{port}/toolbox.zip",
        "publishedAt": "2026-11-29T00:00:00Z",
    }
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


class _UpdateHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: N802 - 静默，不污染测试输出
        pass

    def _write(self, content_type: str, body: bytes, *, slow: bool) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if not slow:
            self.wfile.write(body)
            return
        # 按 64KB 分块、每块 sleep 4ms：让 apply 的后台线程有可观察的下载进度。
        step = 64 * 1024
        for start in range(0, len(body), step):
            self.wfile.write(body[start:start + step])
            self.wfile.flush()
            time.sleep(0.004)

    def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        if self.path.startswith("/manifest.json"):
            self._write("application/json; charset=utf-8", self.server.manifest_bytes, slow=False)
        elif self.path.startswith("/toolbox.zip"):
            self._write("application/zip", self.server.zip_bytes, slow=True)
        else:
            self.send_error(404)


def start_server() -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _UpdateHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="fake-update-server", daemon=True).start()
    return server


# --------------------------------------------------------------------------- 轮询工具
def dispatch(action: str, payload: dict | None = None) -> dict:
    return api_module.dispatch_safe(action, payload or {})


def poll_state(predicate, timeout: float = 20.0, interval: float = 0.01):
    """轮询 update.state 直到 predicate 命中；返回 (最后状态, 全部快照)。"""
    seen: list[dict] = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = dispatch("update.state").get("state") or {}
        snapshot = dict(state)
        seen.append(snapshot)
        if predicate(snapshot):
            return snapshot, seen
        time.sleep(interval)
    raise AssertionError(f"轮询超时，最后状态：{seen[-1] if seen else '无'}")


def wait_until(predicate, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def wait_worker_done(timeout: float = 10.0) -> bool:
    return wait_until(lambda: update._worker is None, timeout=timeout)


# --------------------------------------------------------------------------- 测试用例
def test_check_contract(server) -> None:
    checked = dispatch("update.check", {"manifestUrl": server.manifest_url})
    check("update.check 返回 ok", checked.get("ok") is True, checked)
    check_eq("check.currentVersion == paths.VERSION", checked.get("currentVersion"), paths.VERSION)
    check_eq("check.hasUpdate 为 True", checked.get("hasUpdate"), True)
    latest = checked.get("latest") or {}
    check_eq("check.latest 字段集合不变", set(latest),
             {"version", "notes", "size", "sha256", "zip", "publishedAt"})
    check_eq("latest.version", latest.get("version"), TARGET_VERSION)
    check_eq("latest.size", latest.get("size"), len(server.zip_bytes))
    check_eq("latest.sha256", latest.get("sha256"), hashlib.sha256(server.zip_bytes).hexdigest())
    check("latest.notes 为列表", isinstance(latest.get("notes"), list), latest.get("notes"))


def test_success_flow(server, install_root: str) -> None:
    reset_flow()
    result = dispatch("update.apply", {"manifestUrl": server.manifest_url})
    check("apply 立即返回 ok（不阻塞）", result.get("ok") is True, result)
    check_eq("apply 返回 phase=downloading", result.get("phase"), "downloading")
    check_eq("apply 返回目标版本", result.get("version"), TARGET_VERSION)
    check_eq("apply 返回 total=包大小", result.get("total"), len(server.zip_bytes))

    final_state, seen = poll_state(lambda s: s.get("phase") == "restarting")
    check_eq("最终 phase=restarting", final_state.get("phase"), "restarting")
    check("等待退出钩子被调用", wait_until(lambda: bool(exit_calls)), exit_calls)
    check("退出钩子恰好调用一次（进程未真退出）", len(exit_calls) == 1, exit_calls)
    check("后台线程已结束", wait_worker_done(), update._worker)

    # 阶段顺序：checking → downloading → verifying → extracting → restarting
    for phase in ("checking",) + DOWNLOAD_PHASES:
        check(f"阶段记录包含 {phase}", phase in _phase_log, _phase_log)
    if all(phase in _phase_log for phase in ("checking",) + DOWNLOAD_PHASES):
        indices = [_phase_log.index(phase) for phase in ("checking",) + DOWNLOAD_PHASES]
        check("阶段顺序 checking→downloading→verifying→extracting→restarting",
              indices == sorted(indices), _phase_log)

    # percent 单调不减且最终 100；下载中的进度值确实在变化
    percents = [s["percent"] for s in seen
                if isinstance(s.get("percent"), (int, float))]
    check("轮询到中间进度（0 < percent < 100）",
          any(0 < p < 100 for p in percents), percents[:12])
    check("percent 单调不减", all(a <= b for a, b in zip(percents, percents[1:])), percents)
    check("观测到多个不同进度值", len(set(percents)) >= 3, sorted(set(percents)))
    check_eq("最终 percent=100", final_state.get("percent"), 100)
    check_eq("最终 downloaded=包大小", final_state.get("downloaded"), len(server.zip_bytes))
    check_eq("最终 total=包大小", final_state.get("total"), len(server.zip_bytes))
    check_eq("最终 version", final_state.get("version"), TARGET_VERSION)
    check_eq("STATE 字段集合符合契约", set(final_state), STATE_FIELDS)

    # 更新脚本：只启动一次、文件名固定、UTF-8 BOM、内容含 robocopy / 安装目录
    check("启动更新脚本 1 次", len(launched_scripts) == 1, launched_scripts)
    script_path = launched_scripts[0] if launched_scripts else ""
    check_eq("更新脚本文件名", os.path.basename(script_path), "apply-update.ps1")
    check("更新脚本文件存在", bool(script_path) and os.path.isfile(script_path), script_path)
    if script_path and os.path.isfile(script_path):
        raw = open(script_path, "rb").read()
        check("更新脚本以 UTF-8 BOM 开头", raw.startswith(b"\xef\xbb\xbf"), raw[:8])
        text = raw.decode("utf-8-sig", "replace")
        check("更新脚本包含 robocopy", "robocopy" in text)
        check("更新脚本包含注入的安装目录", install_root in text)
        check("更新脚本包含目标版本号及重启逻辑", "Start-Process" in text)

    staging = os.path.join(paths.data_dir(), "update", "staging")
    check("staging 目录已解压", os.path.isdir(staging), staging)
    if os.path.isdir(staging):
        exes = [name for _, _, names in os.walk(staging) for name in names
                if name.lower().endswith(".exe")]
        check("解压结果包含主程序 exe", bool(exes), exes[:5])


def test_concurrent_guard(server) -> None:
    # 上一个测试把 STATE 留在 restarting（属于进行中阶段），再次 apply 应被拒绝。
    attempt = dispatch("update.apply", {"manifestUrl": server.manifest_url})
    check_eq("更新进行中再次 apply 返回 ok=false", attempt.get("ok"), False)
    check_eq("并发保护文案", attempt.get("error"), "正在更新中，请稍候")
    check_eq("并发保护不改变 phase", dispatch("update.state")["state"]["phase"], "restarting")


def test_source_mode_refusal(server) -> None:
    saved = update._INSTALL_ROOT_OVERRIDE
    update._INSTALL_ROOT_OVERRIDE = None  # 模拟源码运行：_install_root() 返回 ""
    attempt = {}
    try:
        attempt = dispatch("update.apply", {"manifestUrl": server.manifest_url})
    finally:
        update._INSTALL_ROOT_OVERRIDE = saved
    check_eq("源码模式拒绝自动更新（ok=false）", attempt.get("ok"), False)
    check_eq("源码模式拒绝文案保持不变", attempt.get("error"),
             "开发模式（源码运行）不支持自动更新，请使用打包后的版本")


def test_sha256_mismatch(server) -> None:
    reset_flow()
    server.manifest_bytes = make_manifest(server.port, server.zip_bytes, sha256="0" * 64)
    result = dispatch("update.apply", {"manifestUrl": server.manifest_url})
    check("错误路径 apply 仍立即返回 ok=true", result.get("ok") is True, result)

    error_state, seen = poll_state(lambda s: s.get("phase") == "error")
    check_eq("sha256 不符 → phase=error", error_state.get("phase"), "error")
    check_cn("错误信息为中文可读", error_state.get("error"))
    check("错误信息指出校验失败", "校验" in str(error_state.get("error")),
          error_state.get("error"))
    check("失败发生在校验阶段（verifying 早于 error）",
          "verifying" in _phase_log and "error" in _phase_log
          and _phase_log.index("verifying") < _phase_log.index("error"), _phase_log)
    check("错误路径没有启动更新脚本", not launched_scripts, launched_scripts)
    check("错误路径没有触发退出钩子", not exit_calls, exit_calls)
    check("错误后 downloaded=包大小", error_state.get("downloaded") == len(server.zip_bytes),
          error_state.get("downloaded"))
    check("后台线程已结束", wait_worker_done(), update._worker)
    check_eq("STATE 字段集合符合契约（error）", set(error_state), STATE_FIELDS)
    server.manifest_bytes = make_manifest(server.port, server.zip_bytes)


def test_content_length_fallback(server) -> None:
    reset_flow()
    # 清单里 size=0：total 应回退到下载响应的 Content-Length，percent 先为 null。
    server.manifest_bytes = make_manifest(server.port, server.zip_bytes, size=0)
    result = dispatch("update.apply", {"manifestUrl": server.manifest_url})
    check_eq("清单无 size 时 apply.total=0", result.get("total"), 0)

    final_state, _seen = poll_state(lambda s: s.get("phase") == "restarting")
    check_eq("total 回退 Content-Length", final_state.get("total"), len(server.zip_bytes))
    check_eq("percent 最终 100", final_state.get("percent"), 100)
    null_percents = [percent for phase, percent in _state_log
                     if phase == "downloading" and percent is None]
    check("下载阶段出现过 percent=null（总大小未知）", bool(null_percents), _state_log[:8])
    check("最终 downloaded=包大小", final_state.get("downloaded") == len(server.zip_bytes),
          final_state.get("downloaded"))
    check("后台线程已结束", wait_worker_done(), update._worker)
    check("无 sha 错误 → 启动了更新脚本", len(launched_scripts) == 1, launched_scripts)
    check("无 sha 错误 → 退出钩子被调用（进程未真退出）",
          wait_until(lambda: len(exit_calls) == 1), exit_calls)
    server.manifest_bytes = make_manifest(server.port, server.zip_bytes)


def test_final_idle_contract() -> None:
    update._reset_state()
    payload = dispatch("update.state")
    check("update.state 返回 ok", payload.get("ok") is True, payload)
    state = payload.get("state") or {}
    check_eq("state 字段集合符合契约", set(state), STATE_FIELDS)
    check_eq("reset 后 phase=idle", state.get("phase"), "idle")
    check_eq("reset 后 percent=0", state.get("percent"), 0)
    check_eq("reset 后 message 为空", state.get("message"), "")
    check_eq("reset 后 error 为空", state.get("error"), "")
    check_eq("reset 后 version 为空", state.get("version"), "")


def run(name: str, fn) -> bool:
    """执行一个用例；失败只记录不中断整套测试。"""
    try:
        fn()
        return True
    except AssertionError as exc:
        check(f"{name} 用例未中断", False, str(exc))
        return False
    except Exception as exc:  # noqa: BLE001 - 测试兜底
        check(f"{name} 用例未异常", False, f"{type(exc).__name__}: {exc}")
        return False


def main() -> int:
    install_root = os.path.join(_TMP_ROOT, "install")
    os.makedirs(install_root, exist_ok=True)
    server = start_server()
    try:
        server.zip_bytes = make_fake_zip()
        server.port = server.server_address[1]
        server.manifest_url = f"http://127.0.0.1:{server.port}/manifest.json"
        server.manifest_bytes = make_manifest(server.port, server.zip_bytes)

        setup_hooks(install_root)
        update._set_state = _recording_set_state
        update._reset_state()
        _phase_log.clear()
        _state_log.clear()

        print("== 自动更新下载进度条测试 ==")
        print(f"假更新包大小：{len(server.zip_bytes)} 字节，目标版本 v{TARGET_VERSION}，"
              f"当前版本 v{paths.VERSION}")
        run("check 契约", lambda: test_check_contract(server))
        run("成功流程", lambda: test_success_flow(server, install_root))
        run("并发保护", lambda: test_concurrent_guard(server))
        run("源码模式拒绝", lambda: test_source_mode_refusal(server))
        run("sha256 不符", lambda: test_sha256_mismatch(server))
        run("Content-Length 回退", lambda: test_content_length_fallback(server))
        run("state 契约", test_final_idle_contract)
    finally:
        restore_hooks()
        server.shutdown()
        server.server_close()
        shutil.rmtree(_TMP_ROOT, ignore_errors=True)

    total = CHECK_PASS + CHECK_FAIL
    print()
    print(f"结果：{CHECK_PASS}/{total} 通过")
    if CHECK_FAIL:
        for item in FAILURES:
            print(f"  - {item}")
        print("UPDATE PROGRESS TESTS FAILED")
        return 1
    print("ALL UPDATE PROGRESS TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
