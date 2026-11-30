"""ADB 封装：设备发现、截图、滑动、无线连接与配对。

设计要点（Windows 低配电脑）：
- 所有命令带超时与 CREATE_NO_WINDOW，避免黑框闪烁与卡死；
- 截图走 `exec-out screencap -p` 单次往返，直接拿到 PNG 字节，不再 adb pull 落盘；
- 错误统一转成中文，便于前端直接展示。
"""
from __future__ import annotations

import os
import re
import subprocess
import time
import logging
from dataclasses import dataclass
from typing import Iterable

from . import paths

log = logging.getLogger("record_toolbox.adb")
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# adb 的 mDNS 自动连接传输条目，不能作为 -s serial 使用
_MDNS_TRANSPORT_RE = re.compile(r"_adb-tls-(?:connect|pairing)\._tcp\.?$", re.IGNORECASE)


class AdbError(RuntimeError):
    """ADB 相关错误，消息可直接展示给用户。"""


@dataclass
class Device:
    serial: str
    state: str
    model: str = ""
    product: str = ""
    device: str = ""
    transport_id: str = ""
    wireless: bool = False

    def to_dict(self) -> dict:
        return {
            "serial": self.serial,
            "state": self.state,
            "model": self.model,
            "product": self.product,
            "device": self.device,
            "transportId": self.transport_id,
            "wireless": self.wireless,
            "online": self.state == "device",
        }


def _no_window_kwargs() -> dict:
    if os.name == "nt":
        return {"creationflags": NO_WINDOW}
    return {}


class Adb:
    def __init__(self, adb_path: str | None = None, serial: str | None = None) -> None:
        self.adb_path = adb_path or paths.find_adb()
        self.serial = serial or ""

    # ------------------------------------------------------------------ 基础
    def require(self) -> str:
        if not self.adb_path or not os.path.isfile(self.adb_path):
            raise AdbError(
                "没有找到 adb.exe。请把 platform-tools 放到程序目录下的 adb\\ 文件夹，"
                "或在「设置」中手动指定 adb.exe 路径。"
            )
        return self.adb_path

    def run(
        self,
        args: Iterable[str],
        *,
        timeout: float = 20.0,
        serial: str | None = None,
        binary: bool = False,
    ) -> subprocess.CompletedProcess:
        cmd = [self.require(), *args]
        serial = serial if serial is not None else self.serial
        if serial and args and args[0] not in ("start-server", "kill-server", "devices", "mdns"):
            cmd = [cmd[0], "-s", serial, *cmd[1:]]
        try:
            return subprocess.run(
                cmd,
                capture_output=True,
                timeout=timeout,
                **_no_window_kwargs(),
            )
        except subprocess.TimeoutExpired as exc:
            raise AdbError(f"ADB 命令超时（{int(timeout)} 秒）：{' '.join(args)}") from exc
        except OSError as exc:
            raise AdbError(f"无法运行 adb.exe：{exc}") from exc

    def text(self, args: Iterable[str], *, timeout: float = 20.0, serial: str | None = None) -> str:
        proc = self.run(args, timeout=timeout, serial=serial)
        out = proc.stdout.decode("utf-8", "replace")
        err = proc.stderr.decode("utf-8", "replace")
        if proc.returncode != 0:
            message = (err or out).strip() or "ADB 命令执行失败"
            raise AdbError(message)
        return out

    def ensure_server(self) -> None:
        try:
            self.run(["start-server"], timeout=15)
        except AdbError:
            pass

    def version(self) -> str:
        try:
            out = self.text(["version"], timeout=10)
        except AdbError:
            return ""
        return out.strip().splitlines()[0] if out.strip() else ""

    # ------------------------------------------------------------------ 设备
    def devices(self) -> list[Device]:
        self.ensure_server()
        try:
            out = self.text(["devices", "-l"], timeout=15)
        except AdbError:
            return []
        result: list[Device] = []
        for line in out.splitlines()[1:]:
            line = line.strip()
            if not line or line.startswith("*"):
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            # adb 会自动通过 mDNS 记录无线调试传输，serial 形如
            #   adb-ABCD1234-xxxx._adb-tls-connect._tcp
            # 这种条目无法直接作为 `adb -s <serial>` 使用（设备一断开就变成
            # "device 'xxx._adb-tls-connect._tcp' not found"），因此不作为可选设备暴露。
            if _MDNS_TRANSPORT_RE.search(parts[0]):
                log.info("忽略 mDNS 传输条目：%s", parts[0])
                continue
            device = Device(serial=parts[0], state=parts[1])
            device.wireless = ":" in device.serial
            for item in parts[2:]:
                if ":" not in item:
                    continue
                key, _, value = item.partition(":")
                if key == "model":
                    device.model = value.replace("_", " ")
                elif key == "product":
                    device.product = value
                elif key == "device":
                    device.device = value
                elif key == "transport_id":
                    device.transport_id = value
            result.append(device)
        return result

    def first_online(self) -> Device:
        for device in self.devices():
            if device.state == "device":
                return device
        raise AdbError(
            "没有检测到已授权的手机。请用数据线连接手机、打开「USB 调试」，"
            "并在手机上点「允许 USB 调试」。"
        )

    def resolve_online(self, serial: str | None = None) -> str:
        """校验 serial 是否仍在线；只有一个在线设备时自动改用真实 serial。

        这样即使前端保存过已失效的 serial（例如无线调试端口变化、
        mDNS 传输条目消失），也只需刷新设备即可恢复，而不是每条命令都报
        "device not found"。
        """
        devices = self.devices()
        online = [d for d in devices if d.state == "device"]
        wanted = (serial or "").strip()
        if wanted and any(d.serial == wanted for d in online):
            return wanted
        if len(online) == 1:
            if wanted:
                log.info("设备 %s 已断开，自动改用在线设备 %s", wanted, online[0].serial)
            return online[0].serial
        if not online:
            raise AdbError(
                "没有检测到已连接且已授权的手机。请插好数据线并打开「USB 调试」，"
                "或在「连接设备」里重新连接无线调试后再试。"
            )
        raise AdbError("之前选择的设备已断开，请点「刷新设备」后重新选择。")

    # -------------------------------------------------------------- 设备信息
    def screen_size(self, serial: str | None = None) -> tuple[int, int]:
        out = self.text(["shell", "wm", "size"], serial=serial)
        matches = re.findall(r"(\d+)x(\d+)", out)
        if not matches:
            raise AdbError("无法获取手机屏幕尺寸")
        width, height = max(matches, key=lambda m: int(m[0]) * int(m[1]))
        return int(width), int(height)

    def density(self, serial: str | None = None) -> int:
        try:
            out = self.text(["shell", "wm", "density"], serial=serial)
            match = re.search(r"(\d+)", out)
            return int(match.group(1)) if match else 420
        except AdbError:
            return 420

    def status_bar_height(self, serial: str | None = None) -> int:
        """读取系统状态栏高度（像素）。只读 dumpsys，不修改手机设置。"""
        try:
            out = self.text(["shell", "dumpsys", "window", "displays"], serial=serial, timeout=25)
            match = re.search(r"type=statusBars frame=\[(\d+),(\d+)\]\[(\d+),(\d+)\]", out)
            if match:
                height = int(match.group(4)) - int(match.group(2))
                if 0 < height < 400:
                    return height
        except AdbError:
            pass
        try:
            _width, height = self.screen_size(serial=serial)
            return max(24, int(round(height * 0.05)))
        except AdbError:
            return 0

    def android_version(self, serial: str | None = None) -> str:
        try:
            return self.text(["shell", "getprop", "ro.build.version.release"], serial=serial).strip()
        except AdbError:
            return ""

    def top_activity(self, serial: str | None = None) -> str:
        try:
            out = self.text(["shell", "dumpsys", "window"], serial=serial, timeout=20)
        except AdbError:
            return ""
        match = re.search(r"mCurrentFocus=Window\{[^}]*? ([^/\s}]+/[A-Za-z0-9_.$]+)", out)
        if match:
            return match.group(1)
        match = re.search(r"mFocusedApp=.*? ([^/\s}]+/[A-Za-z0-9_.$]+)", out)
        return match.group(1) if match else ""

    def device_info(self, serial: str | None = None) -> dict:
        width, height = self.screen_size(serial)
        return {
            "width": width,
            "height": height,
            "density": self.density(serial),
            "android": self.android_version(serial),
            "topActivity": self.top_activity(serial),
        }

    # -------------------------------------------------------------- 截图/操作
    def screencap_png(self, serial: str | None = None, retries: int = 2) -> bytes:
        last_error = ""
        for attempt in range(retries + 1):
            proc = self.run(
                ["exec-out", "screencap", "-p"],
                timeout=30,
                serial=serial,
                binary=True,
            )
            data = proc.stdout or b""
            if data.startswith(PNG_SIGNATURE) and len(data) > 1024:
                return data
            last_error = (proc.stderr or b"").decode("utf-8", "replace").strip()
            time.sleep(0.35 * (attempt + 1))
        raise AdbError(
            "手机截图失败" + (f"（{last_error}）" if last_error else "")
            + "。请确认手机未锁屏、微信在前台，并保持「USB 调试」授权。"
        )

    def swipe(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        duration_ms: int = 500,
        serial: str | None = None,
    ) -> None:
        self.run(
            [
                "shell",
                "input",
                "swipe",
                str(int(x1)),
                str(int(y1)),
                str(int(x2)),
                str(int(y2)),
                str(int(duration_ms)),
            ],
            timeout=20,
            serial=serial,
        )

    def drag(
        self,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        steps: int = 10,
        hold_ms: int = 350,
        serial: str | None = None,
    ) -> None:
        """用 motionevent 做「慢速拖动」，松手前停一下，避免 input swipe 的 fling 惯性。

        真机上 `input swipe` 会按松手速度继续滑行，实测滑动 1823px 时页面实际移动
        2463px，导致相邻截图没有重叠甚至漏内容；motionevent 逐步移动并在最后停顿，
        松手速度接近 0，页面位移基本等于手指位移。
        """
        x = int(x1)
        start_y = int(y1)
        end_y = int(y2)
        total_steps = max(2, min(int(steps), 24))
        commands = ["input motionevent DOWN %d %d" % (x, start_y)]
        for index in range(1, total_steps + 1):
            step_y = int(start_y + (end_y - start_y) * index / total_steps)
            commands.append("input motionevent MOVE %d %d" % (x, step_y))
            commands.append("sleep 0.12")
        if hold_ms > 0:
            commands.append("input motionevent MOVE %d %d" % (x, end_y))
            commands.append("sleep %.2f" % (max(0, int(hold_ms)) / 1000.0))
        commands.append("input motionevent UP %d %d" % (x, end_y))
        self.run(["shell", "; ".join(commands)], timeout=40, serial=serial)

    def tap(self, x: int, y: int, serial: str | None = None) -> None:
        self.run(["shell", "input", "tap", str(int(x)), str(int(y))], timeout=20, serial=serial)

    def keyevent(self, code: int | str, serial: str | None = None) -> None:
        self.run(["shell", "input", "keyevent", str(code)], timeout=20, serial=serial)

    def hide_keyboard(self, serial: str | None = None) -> bool:
        """若输入法当前正在显示，则按一次返回键收起，返回是否执行过。

        开始截图前调用：微信输入框处于聚焦状态时截图会截到键盘，
        且首屏的「键盘弹出/收起」会让页面高度变化、影响重叠计算。
        """
        try:
            output = self.text(["shell", "dumpsys", "input_method"], timeout=10, serial=serial)
        except AdbError:
            return False
        if "mInputShown=true" not in output:
            return False
        try:
            self.keyevent(4, serial=serial)
            return True
        except AdbError:
            return False

    def wake(self, serial: str | None = None) -> None:
        """点亮屏幕、尝试收掉锁屏界面，并在截图期间保持常亮。

        息屏或锁屏状态下 `screencap` 往往返回全黑图，所以开始截图前先调用这里；
        若手机设置了密码/指纹锁，`wm dismiss-keyguard` 不会绕过安全锁，会保持锁屏，
        此时由前端提示用户手工解锁。
        """
        try:
            self.run(["shell", "svc", "power", "stayon", "true"], timeout=10, serial=serial)
        except AdbError:
            pass
        # 只发 WAKEUP(224)：MENU(82) 在部分机型/前台应用会触发菜单或输入法相关行为，
        # 曾导致开始导出时微信输入框被聚焦、键盘弹出，第一屏截到键盘。
        try:
            self.run(["shell", "input", "keyevent", "224"], timeout=10, serial=serial)
        except AdbError:
            pass
        try:
            self.run(["shell", "wm", "dismiss-keyguard"], timeout=10, serial=serial)
        except AdbError:
            pass

    def stop_stayon(self, serial: str | None = None) -> None:
        try:
            self.run(["shell", "svc", "power", "stayon", "false"], timeout=10, serial=serial)
        except AdbError:
            pass

    # -------------------------------------------------------------- 无线连接
    def wlan_ip(self, serial: str | None = None) -> str:
        candidates: list[str] = []
        for args in (
            ["shell", "ip", "-4", "addr", "show", "wlan0"],
            ["shell", "ip", "-4", "addr", "show", "wlan1"],
            ["shell", "ip", "-4", "route"],
        ):
            try:
                out = self.text(args, serial=serial, timeout=15)
            except AdbError:
                continue
            for match in re.finditer(r"inet\s+(\d{1,3}(?:\.\d{1,3}){3})", out):
                ip = match.group(1)
                if not ip.startswith("127.") and ip not in candidates:
                    candidates.append(ip)
        for ip in candidates:
            if ip.startswith(("192.168.", "10.", "172.")):
                return ip
        return candidates[0] if candidates else ""

    def enable_tcpip(self, port: int = 5555, serial: str | None = None) -> str:
        out = self.text(["tcpip", str(port)], serial=serial, timeout=30)
        for _ in range(20):
            if "restarting" in out or "restarted" in out:
                break
            time.sleep(0.3)
        # tcpip 重启 adbd 后设备会短暂掉线，稍等再探测
        for _ in range(30):
            devices = self.devices()
            if any(device.state == "device" for device in devices):
                break
            time.sleep(0.5)
        return out.strip()

    def connect(self, host: str, port: int = 5555) -> str:
        out = self.text(["connect", f"{host}:{port}"], timeout=30)
        text = out.strip()
        if "cannot" in text or "failed" in text or "unable" in text:
            hint = "请确认手机与电脑连接在同一个 Wi-Fi。"
            lowered = text.lower()
            if "10061" in text or "refused" in lowered or port == 5555:
                hint = (
                    "端口可能填成了 5555：手机「无线调试」页面上显示的端口是动态端口（例如 192.168.0.107:43361，"
                    "请填冒号后面的数字）。5555 只有在 USB 连接后点「开启无线调试」的方式才可用。"
                    "也可以点「自动发现并连接」让程序自己找。"
                )
            raise AdbError(f"无线连接失败：{text}。{hint}")
        return text

    def disconnect(self, host: str, port: int = 5555) -> None:
        try:
            self.text(["disconnect", f"{host}:{port}"], timeout=15)
        except AdbError:
            pass

    def pair(self, host: str, port: int, code: str) -> str:
        out = self.text(["pair", f"{host}:{port}", code], timeout=45)
        text = out.strip()
        if "Successfully paired" not in text and "successfully paired" not in text.lower():
            raise AdbError(f"配对失败：{text or '没有返回结果'}。请确认配对码与端口来自同一个「与设备配对」弹窗。")
        return text

    def discover_connect_port(self, host: str = "", timeout: float = 8.0) -> dict:
        """轮询 mDNS，寻找可用于「连接」的无线调试端口。

        返回 {"name","host","port","type","services"}（找到时）或 {"services": [...]}。
        """
        deadline = time.time() + max(1.0, float(timeout))
        last: list[dict] = []
        while True:
            try:
                services = [item for item in self.mdns_services() if item.get("type") == "connect"]
            except AdbError:
                services = []
            last = services
            if host:
                matched = [item for item in services if item.get("host") == host]
                if matched:
                    found = dict(matched[0])
                    found["services"] = services
                    return found
            elif services:
                found = dict(services[0])
                found["services"] = services
                return found
            if time.time() >= deadline:
                break
            time.sleep(0.6)
        return {"services": last}

    def mdns_services(self) -> list[dict]:
        """`adb mdns services` 输出解析，用于自动发现配对/连接端口。"""
        try:
            out = self.text(["mdns", "services"], timeout=15)
        except AdbError:
            return []
        services: list[dict] = []
        for line in out.splitlines():
            line = line.strip()
            if not line or "_adb" not in line:
                continue
            parts = line.split()
            if len(parts) < 2:
                continue
            name = parts[0]
            # `adb mdns services` 输出三列：名称、服务类型、地址:端口（用制表符分隔）
            endpoint = parts[2] if len(parts) > 2 else parts[1] if len(parts) > 1 else ""
            match = re.search(r"(\d{1,3}(?:\.\d{1,3}){3}):(\d{2,5})", endpoint)
            if not match:
                continue
            services.append(
                {
                    "name": name,
                    "type": "pairing" if "pairing" in name else "connect",
                    "host": match.group(1),
                    "port": int(match.group(2)),
                }
            )
        return services


def list_devices(adb_path: str | None = None) -> dict:
    """前端「检测设备」入口。"""
    adb = Adb(adb_path=adb_path)
    path = adb.adb_path or ""
    try:
        devices = [device.to_dict() for device in adb.devices()]
        error = ""
    except AdbError as exc:
        devices, error = [], str(exc)
    return {
        "adbPath": path,
        "adbFound": bool(path and os.path.isfile(path)),
        "adbVersion": adb.version() if path else "",
        "devices": devices,
        "error": error,
    }
