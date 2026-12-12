"""迈从 G98 V3 电量托盘

托盘图标显示百分比，悬停提示电量与充电状态，左键单击弹小浮窗，右键菜单可刷新/自启/退出。

数据来源：
- 端口 17359 空闲时，本进程内置桥接服务（与岛仔插件共用同一个 HTTP 接口）；
- 端口已被占用时，说明已有桥接在跑（例如计划任务），本进程改为读它的 HTTP，不重复读写设备。

托盘程序不写键盘配置，只发只读 getBattery 查询（VID 3837 / PID 1015 / usage 0xFF80 / 接口 2）。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from http.server import ThreadingHTTPServer

import queue
import tkinter as tk
from PIL import Image, ImageDraw, ImageFont
import pystray

BASE = os.path.dirname(os.path.abspath(__file__))
BRIDGE_DIR = os.path.join(os.path.dirname(BASE), "bridge")
sys.path.insert(0, BRIDGE_DIR)
import mchose_bridge as bridge  # noqa: E402

LOG_PATH = os.path.join(BASE, "tray.log")
APP_NAME = "迈从 G98 V3 电量"
PYTHONW = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
AUTORUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTORUN_NAME = "MCHOSE G98V3 Tray"
REFRESH_SECONDS = 10
FONT_PATH = r"C:\Windows\Fonts\arialbd.ttf"

GREEN, AMBER, RED, GREY = "#4CC38A", "#F5A524", "#E5484D", "#8A93A3"
STATE_TEXT = {"charging": "充电中", "full": "已充满", "no-charge": "未充电", "unknown": "充电状态未知"}

_state = {"mode": None, "payload": None, "at": 0.0, "stale_level": None, "error": None}
_lock = threading.Lock()


def log(msg: str):
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 256 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


# ---------- 数据 ----------

def start_server() -> str:
    """能抢到端口就当服务，抢不到就读别人的。"""
    try:
        server = ThreadingHTTPServer((bridge.HOST, bridge.PORT), bridge.Handler)
    except OSError as exc:
        log(f"端口 {bridge.PORT} 被占用：{exc}")
        return "remote"
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    log(f"内置桥接已启动 http://{bridge.HOST}:{bridge.PORT}/status")
    return "serve"


def read_via_http() -> dict | None:
    try:
        with urllib.request.urlopen(f"http://{bridge.HOST}:{bridge.PORT}/status", timeout=2) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def refresh_data() -> dict:
    with _lock:
        payload = bridge.cached_collect() if _state["mode"] == "serve" else read_via_http()
        if payload is None:
            payload = {"ok": False, "updated": int(time.time()), "devices": [],
                       "offline": [{"code": "bridge-down", "reason": "桥接没有响应"}]}
        _state["payload"] = payload
        _state["at"] = time.time()
        dev = (payload.get("devices") or [None])[0]
        if dev and isinstance(dev.get("battery"), int):
            _state["stale_level"] = dev["battery"]
        return payload


def snapshot() -> dict:
    """把数据整理成界面要用的形状。"""
    with _lock:
        payload = _state["payload"] or {}
        at = _state["at"]
        stale = _state["stale_level"]
    devices = payload.get("devices") or []
    dev = devices[0] if devices else None
    if dev:
        pct = dev.get("battery")
        return {
            "live": True,
            "name": (dev.get("name") or "MCHOSE G98 V3 2.4G").replace("MCHOSE ", "迈从 ").replace(" 2.4G", ""),
            "pct": pct if isinstance(pct, int) else None,
            "state": dev.get("chargeState") or "unknown",
            "charging": bool(dev.get("charging")),
            "at": at,
            "reason": "",
        }
    offline = (payload.get("offline") or [{}])[0]
    code = offline.get("code")
    reason = {"no-answer": "键盘休眠，暂无读数", "not-connected": "未检测到接收器",
              "open-failed": "接收器被占用", "write-failed": "接收器被占用",
              "bridge-down": "桥接没有响应"}.get(code, offline.get("reason") or "暂无数据")
    return {"live": False, "name": "迈从 G98 V3", "pct": stale, "state": "unknown",
            "charging": False, "at": at, "reason": reason}


# ---------- 图标 ----------

def level_color(pct: int | None) -> str:
    if pct is None:
        return GREY
    if pct >= 60:
        return GREEN
    if pct >= 25:
        return AMBER
    return RED


def make_icon(snap: dict) -> Image.Image:
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    col = level_color(snap["pct"]) if snap["live"] else GREY

    if snap["pct"] is not None:
        text = str(snap["pct"])
        fsize = 34 if len(text) <= 2 else 26
    else:
        text = "--"
        fsize = 28
    font = ImageFont.truetype(FONT_PATH, fsize)
    box = d.textbbox((0, 0), text, font=font)
    tw, th = box[2] - box[0], box[3] - box[1]
    d.text(((size - tw) / 2 - box[0], 26 - th / 2 - box[1]), text, font=font, fill=col)

    # 底部比例横轨
    bar_y, bar_h = 51, 5
    d.rounded_rectangle([6, bar_y, size - 6, bar_y + bar_h], radius=2, fill=(255, 255, 255, 60))
    if snap["pct"]:
        w = (size - 14) * min(100, max(0, snap["pct"])) / 100
        d.rounded_rectangle([6, bar_y, 6 + w, bar_y + bar_h], radius=2, fill=col)

    # 充电闪电（右上角小三角，16px 下也能看出亮色块）
    if snap["charging"]:
        d.polygon([(46, 4), (56, 4), (50, 14), (58, 14), (44, 26), (49, 16), (42, 16)], fill="#FFFFFF")
    return img


def tooltip(snap: dict) -> str:
    if snap["live"] and snap["pct"] is not None:
        state = STATE_TEXT.get(snap["state"], "充电状态未知")
        return f"{snap['name']} · {snap['pct']}% · {state}"
    if snap["pct"] is not None:
        return f"{snap['name']} · 旧读数 {snap['pct']}% · {snap['reason']}"
    return f"{snap['name']} · {snap['reason']}"


# ---------- 浮窗 ----------

class Popup:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.win: tk.Toplevel | None = None
        self._anchor: tuple[int, int] | None = None
        self._opened_at = 0.0
        self._rect = None
        self._prev_down = False
        self._polling = False
        self._queue: queue.Queue = queue.Queue()

    def request(self, snap: dict):
        """在 pystray 线程里调用：只入队，真正的 Tk 操作交给主线程（否则会闪出默认 tk 窗口）。"""
        self._queue.put(snap)

    def pump(self):
        try:
            while True:
                snap = self._queue.get_nowait()
                self.show(snap)
        except queue.Empty:
            pass
        self.root.after(80, self.pump)

    def show(self, snap: dict):
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:
                pass
            self.win = None

        pct_text = f"{snap['pct']}%" if snap["pct"] is not None else "—"
        if snap["live"]:
            second = STATE_TEXT.get(snap["state"], "充电状态未知")
            third = "更新于 " + time.strftime("%H:%M:%S", time.localtime(snap["at"]))
        else:
            second = snap["reason"]
            third = ("上次读数停在 " + time.strftime("%H:%M:%S", time.localtime(snap["at"]))) if snap["at"] else ""
        col = level_color(snap["pct"]) if snap["live"] else GREY

        win = tk.Toplevel(self.root)
        self.win = win
        # 先隐藏再设置无边框，避免映射一帧带标题栏的空窗口（会闪一个 "tk" 白框）
        win.withdraw()
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg="#1E2430")

        body = tk.Frame(win, bg="#1E2430", padx=16, pady=12)
        body.pack()
        tk.Label(body, text=snap["name"], bg="#1E2430", fg="#E8ECF3",
                 font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w")
        tk.Label(body, text=pct_text, bg="#1E2430", fg=col,
                 font=("Microsoft YaHei UI", 26, "bold")).pack(anchor="w", pady=(2, 0))
        tk.Label(body, text=second, bg="#1E2430", fg="#C6D0DE",
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w")
        if third:
            tk.Label(body, text=third, bg="#1E2430", fg="#8A93A3",
                     font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(2, 0))
        tk.Label(body, text="2.4G 无线 · 点别处关闭", bg="#1E2430", fg="#5E6774",
                 font=("Microsoft YaHei UI", 8)).pack(anchor="w", pady=(6, 0))

        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        x, y = self.anchor()
        sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
        x = min(max(x - w // 2, 8), sw - w - 8)
        y = y - h - 10 if y - h - 10 >= 8 else y + 26   # 默认在图标正上方
        win.geometry(f"{w}x{h}+{x}+{y}")
        win.deiconify()
        win.lift()
        self._rect = (x, y, w, h)

        for w_ in (win, body):
            w_.bind("<Button-1>", lambda e: self.close())
        win.bind("<Escape>", lambda e: self.close())
        # 点空白处（焦点转移）也关闭；刚弹出的 300ms 内忽略，避免抢焦点失败误关
        self._opened_at = time.time()
        win.after(8000, self.close)
        self._prev_down = False
        if not self._polling:
            self._polling = True
            self.root.after(60, self._poll)

    def _poll(self):
        """点窗口外面也关掉：轮询左键按下沿 + 光标是否在弹窗矩形外。"""
        if self.win is None:
            self._polling = False
            return
        try:
            down = bool(ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000)
            if down and not self._prev_down and time.time() - self._opened_at > 0.25 and self._rect:
                pt = wintypes.POINT()
                ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                x, y, w, h = self._rect
                inside = x <= pt.x <= x + w and y <= pt.y <= y + h
                if not inside:
                    self._prev_down = down
                    self.close()
                    self._polling = False
                    return
            self._prev_down = down
        except Exception:
            pass
        self.root.after(60, self._poll)

    def anchor(self) -> tuple[int, int]:
        """弹窗锚点：优先用托盘图标位置（点图标时鼠标就在它上面），之后固定不再变。"""
        if self._anchor is not None:
            return self._anchor
        try:
            pt = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            self._anchor = (pt.x, pt.y)
        except Exception:
            self._anchor = (200, 200)
        return self._anchor

    def close(self):
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:
                pass
            self.win = None


# ---------- 自启 ----------

def autostart_enabled() -> bool:
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTORUN_KEY) as key:
            value, _ = winreg.QueryValueEx(key, AUTORUN_NAME)
            return bool(value)
    except FileNotFoundError:
        return False
    except OSError:
        return False


def set_autostart(enable: bool):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTORUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if enable:
                cmd = f'"{PYTHONW}" "{os.path.abspath(__file__)}"'
                winreg.SetValueEx(key, AUTORUN_NAME, 0, winreg.REG_SZ, cmd)
            else:
                try:
                    winreg.DeleteValue(key, AUTORUN_NAME)
                except FileNotFoundError:
                    pass
        log(f"开机自启={'开' if enable else '关'}")
    except Exception:
        log("写自启项失败：\n" + traceback.format_exc())


# ---------- 托盘 ----------

def single_instance() -> bool:
    handle = ctypes.windll.kernel32.CreateMutexW(None, False, "MCHOSE_G98V3_TRAY")
    return ctypes.windll.kernel32.GetLastError() != 183  # ERROR_ALREADY_EXISTS


def build_menu(popup: Popup, refresh_now):
    def item(text, action=None, **kw):
        return pystray.MenuItem(text, action, **kw)

    snap = snapshot()
    pct_core = f"{snap['pct']}%" if snap["pct"] is not None else "—"
    pct = pct_core if snap["live"] else f"旧 {pct_core}"
    state = STATE_TEXT.get(snap["state"], "充电状态未知") if snap["live"] else snap["reason"]
    updated = time.strftime("%H:%M:%S", time.localtime(snap["at"])) if snap["at"] else "—"
    mode_text = "桥接：本进程内置" if _state["mode"] == "serve" else "桥接：读取已有服务"

    def toggle_autostart(i, it):
        set_autostart(not autostart_enabled())
        i.menu = build_menu(popup, refresh_now)

    return pystray.Menu(
        item(f"{APP_NAME} · {pct}", None, enabled=False),
        item(f"{state} · 更新 {updated}", None, enabled=False),
        item(mode_text, None, enabled=False),
        pystray.Menu.SEPARATOR,
        item("显示状态", lambda i, it: popup.request(snapshot()), default=True),
        item("立即刷新", lambda i, it: refresh_now()),
        pystray.Menu.SEPARATOR,
        item("开机自启", toggle_autostart, checked=lambda it: autostart_enabled()),
        item("打开数据接口", lambda i, it: webbrowser.open(f"http://{bridge.HOST}:{bridge.PORT}/diag")),
        pystray.Menu.SEPARATOR,
        item("退出", lambda i, it: i.stop()),
    )


def main():
    if not single_instance():
        log("已有实例在运行，退出")
        return

    mode = start_server()
    if mode == "remote":
        probe = read_via_http()
        if probe is None:
            log(f"端口 {bridge.PORT} 被其他程序占用，且读不到桥接数据")
        else:
            log("端口已被现有桥接服务占用，托盘改为读取它")
    _state["mode"] = mode
    log(f"启动完成，模式={mode}")

    refresh_data()

    root = tk.Tk()
    # 彻底藏起来：1x1、屏外、无边框，避免首次显示时闪一下默认窗口
    root.overrideredirect(True)
    root.geometry("1x1+-10000+-10000")
    root.withdraw()
    popup = Popup(root)
    root.after(80, popup.pump)

    def refresh_now():
        refresh_data()
        snap = snapshot()
        icon.icon = make_icon(snap)
        icon.title = tooltip(snap)
        icon.menu = build_menu(popup, refresh_now)

    icon = pystray.Icon("mchose-g98v3", make_icon(snapshot()), tooltip(snapshot()),
                        menu=build_menu(popup, refresh_now))

    def tick():
        try:
            refresh_now()
        except Exception:
            log("刷新失败：\n" + traceback.format_exc())
        root.after(REFRESH_SECONDS * 1000, tick)

    root.after(REFRESH_SECONDS * 1000, tick)
    if not autostart_enabled():
        set_autostart(True)

    threading.Thread(target=icon.run, daemon=True).start()

    def report():
        time.sleep(2)
        log(f"托盘图标可见={icon.visible}，提示={icon.title}")
    threading.Thread(target=report, daemon=True).start()

    try:
        root.mainloop()
    finally:
        log("退出")


if __name__ == "__main__":
    main()
