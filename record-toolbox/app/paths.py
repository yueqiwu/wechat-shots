"""路径与运行环境工具（兼容源码运行与 PyInstaller 打包运行）。

从 1.0.12 起采用「便携」策略：
- 数据目录默认在安装目录下的「数据」文件夹（不再写 C 盘）；
- 默认导出目录在安装目录下的「导出」文件夹；
- 安装目录不可写（如装在 Program Files）时回退到 %LOCALAPPDATA%\\RecordToolbox；
- 环境变量 RTB_DATA_DIR / RTB_INSTALL_DIR 可覆盖（自动化测试、便携部署用）。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

APP_NAME = "笔录工具箱"
APP_ID = "RecordToolbox"
VERSION = "1.0.15"

_MIGRATED = False


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def project_root() -> str:
    """源码根目录（record-toolbox/）。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def install_root() -> str:
    """程序安装目录：打包运行为 exe 所在目录，源码运行为工程目录。"""
    override = os.environ.get("RTB_INSTALL_DIR")
    if override:
        return os.path.abspath(override)
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return project_root()


def resource_path(*parts: str) -> str:
    """打包后资源位于 _MEIPASS；源码运行时位于工程根目录。"""
    base = getattr(sys, "_MEIPASS", None) or project_root()
    return os.path.join(base, *parts)


def _is_writable_dir(path: str) -> bool:
    """目录可创建且可写（用于判断能否把数据放进安装目录）。"""
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, ".write-test")
        with open(probe, "w", encoding="utf-8") as fh:
            fh.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def legacy_data_dir() -> str:
    """旧版本数据目录：%LOCALAPPDATA%\\RecordToolbox（仅用于迁移/回退）。"""
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, APP_ID)


def data_dir() -> str:
    """数据目录（设置/日志/临时截图/上传/更新暂存）。"""
    override = os.environ.get("RTB_DATA_DIR")
    if override:
        path = os.path.abspath(override)
        os.makedirs(path, exist_ok=True)
        return path
    target = os.path.join(install_root(), "数据")
    if _is_writable_dir(target):
        return target
    path = legacy_data_dir()
    os.makedirs(path, exist_ok=True)
    return path


def default_export_dir() -> str:
    """默认导出目录：安装目录下的「导出」文件夹。"""
    target = os.path.join(install_root(), "导出")
    if _is_writable_dir(target):
        return target
    path = os.path.join(data_dir(), "exports")
    os.makedirs(path, exist_ok=True)
    return path


def logs_dir() -> str:
    path = os.path.join(data_dir(), "logs")
    os.makedirs(path, exist_ok=True)
    return path


def sessions_dir() -> str:
    path = os.path.join(data_dir(), "sessions")
    os.makedirs(path, exist_ok=True)
    return path


def open_in_explorer(path: str, select: str | None = None) -> bool:
    """打开目录/文件所在位置。

    Windows 资源管理器不会主动刷新已打开窗口，直接 os.startfile 目录时新文件
    往往要手动按 F5 才出现；这里优先用 /select 打开（顺带刷新视图）。
    """
    if not path:
        return False
    target = os.path.abspath(path)
    try:
        if select and os.path.isfile(select):
            target = os.path.abspath(select)
        elif os.path.isdir(target):
            first = ""
            try:
                with os.scandir(target) as entries:
                    for entry in entries:
                        if entry.is_file():
                            first = entry.path
                            break
            except OSError:
                first = ""
            if first:
                target = first
        if os.path.isfile(target):
            subprocess.Popen(["explorer.exe", "/select,%s" % target])
        else:
            subprocess.Popen(["explorer.exe", target])
        return True
    except OSError:
        pass
    try:
        os.startfile(target)  # type: ignore[attr-defined]
        return True
    except OSError:
        return False


def bundled_adb_candidates() -> list[str]:
    """打包/源码环境里随附的 adb.exe 候选路径。"""
    names = ["adb/adb.exe", "platform-tools/adb.exe", "adb.exe"]
    out = []
    for name in names:
        out.append(resource_path(*name.split("/")))
        out.append(os.path.join(project_root(), *name.split("/")))
    return out


def find_adb(explicit: str | None = None) -> str | None:
    """定位 adb.exe：设置 > 随附 > PATH > 常见 Android SDK 位置。"""
    if explicit and os.path.isfile(explicit):
        return explicit
    for cand in bundled_adb_candidates():
        if os.path.isfile(cand):
            return cand
    from shutil import which

    on_path = which("adb")
    if on_path:
        return on_path
    local = os.environ.get("LOCALAPPDATA", "")
    for cand in (
        os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe"),
        r"C:\Android\platform-tools\adb.exe",
        r"C:\platform-tools\adb.exe",
    ):
        if os.path.isfile(cand):
            return cand
    return None


def _migrate_legacy_data() -> None:
    """首次升级到 1.0.12+ 时，把旧数据目录里的设置与自定义模板迁移过来。"""
    target = data_dir()
    legacy = legacy_data_dir()
    if os.path.normcase(os.path.abspath(target)) == os.path.normcase(os.path.abspath(legacy)):
        return
    if not os.path.isdir(legacy):
        return
    try:
        src_settings = os.path.join(legacy, "settings.json")
        dst_settings = os.path.join(target, "settings.json")
        if os.path.isfile(src_settings) and not os.path.exists(dst_settings):
            data = {}
            try:
                with open(src_settings, encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                data = {}
            output_dir = str(data.get("output_dir") or "").strip()
            low = output_dir.lower()
            if output_dir and (not os.path.isdir(output_dir) or "\\temp\\" in low or "\\tmp\\" in low):
                # 旧版自动化测试曾把临时目录写进设置，迁移时丢弃
                data["output_dir"] = ""
            os.makedirs(target, exist_ok=True)
            with open(dst_settings, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
        src_tpl = os.path.join(legacy, "bill-templates")
        dst_tpl = os.path.join(target, "bill-templates")
        if os.path.isdir(src_tpl):
            os.makedirs(dst_tpl, exist_ok=True)
            for name in os.listdir(src_tpl):
                src = os.path.join(src_tpl, name)
                dst = os.path.join(dst_tpl, name)
                if os.path.isfile(src) and not os.path.exists(dst):
                    shutil.copy2(src, dst)
    except OSError:
        pass


def ensure_dirs() -> None:
    global _MIGRATED
    for fn in (data_dir, logs_dir, sessions_dir):
        fn()
    if not _MIGRATED:
        _MIGRATED = True
        _migrate_legacy_data()
