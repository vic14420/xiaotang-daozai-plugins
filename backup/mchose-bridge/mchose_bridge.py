"""迈从 G98 V3 2.4G 接收器电量桥接服务。

岛仔插件只能读本机回环 HTTP，所以这里把接收器的 HID 查询包成 GET /status。

协议来源：M HUB 网页驱动（瓷轴 cz SDK）HidSession 层，
  报告 ID 0x4D，帧 = [ver=1, flags=3, len, cmdLo, cmdHi, biz=0, seq, data..., xor]
  getBattery 命令 = 2308 (0x0904)，响应 data[0]=充电状态(0未充/1充电/2满)，
  data[1]=电量百分比。已在 3837:1015 接收器上实测通过。

只做只读查询，不发送任何写配置指令。
"""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import hid

HOST, PORT = "127.0.0.1", 17359
LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bridge.log")
REPORT_ID = 0x4D
CMD_BATTERY = 0x0904
REPORT_SIZE = 64
CACHE_SECONDS = 4
ATTEMPTS = 3
READ_TIMEOUT_MS = 120
CHARGING = {0: "no-charge", 1: "charging", 2: "full"}

_lock = threading.Lock()
_cache = {"at": 0.0, "payload": None}


def build_frame(command: int, data: bytes = b"", seq: int = 0) -> bytes:
    body = [0x01, 0x03, len(data), command & 0xFF, (command >> 8) & 0xFF, 0x00, seq & 0xFF]
    body += list(data)
    xor = 0
    for b in body[1:]:
        xor ^= b
    frame = bytes([REPORT_ID] + body + [xor & 0xFF])
    return frame + bytes(REPORT_SIZE - len(frame))


def parse_reply(buf) -> dict | None:
    b = bytes(buf)
    if len(b) < 10 or b[0] != REPORT_ID or b[1] != 0x01:
        return None
    length = b[3]
    command = b[4] | (b[5] << 8)
    if command != CMD_BATTERY or length < 2 or 8 + length > len(b):
        return None
    level = b[9]
    if level > 100:
        return None
    state = b[8]
    return {"battery": level, "chargeState": CHARGING.get(state, "unknown"),
            "charging": state in (1, 2)}


def vendor_collections(dev_filter: dict | None = None):
    found = []
    for d in hid.enumerate(0, 0):
        if d.get("usage_page") != 0xFF80 or d.get("usage") != 0x01:
            continue
        if dev_filter and (d["vendor_id"], d["product_id"]) != (dev_filter["vendor_id"], dev_filter["product_id"]):
            continue
        found.append(d)
    return found


def read_device(entry: dict) -> dict:
    dev = hid.device()
    try:
        dev.open_path(entry["path"])
    except (OSError, IOError) as exc:
        return {"online": False, "reason": f"open failed: {exc}"}
    try:
        dev.set_nonblocking(1)
        frame = build_frame(CMD_BATTERY)
        for _ in range(ATTEMPTS):
            try:
                sent = dev.write(frame)
            except (OSError, ValueError) as exc:
                return {"online": False, "reason": f"write failed: {exc}"}
            if sent != REPORT_SIZE:
                return {"online": False, "reason": f"write short: {sent}"}
            deadline = time.time() + 0.3
            while time.time() < deadline:
                try:
                    resp = dev.read(REPORT_SIZE, timeout_ms=READ_TIMEOUT_MS)
                except (OSError, ValueError):
                    break
                got = parse_reply(resp) if resp else None
                if got:
                    return {"online": True, **got}
        return {"online": False, "reason": "no answer (键盘可能休眠)"}
    finally:
        try:
            dev.close()
        except Exception:
            pass


def collect() -> dict:
    devices, errors = [], []
    for entry in vendor_collections():
        vid, pid = entry["vendor_id"], entry["product_id"]
        name = (entry.get("product_string") or "").strip() or "迈从 2.4G 接收器"
        reading = read_device(entry)
        if reading.get("online"):
            devices.append({
                "id": f"{vid:04x}:{pid:04x}",
                "name": name,
                "kind": "keyboard",
                "link": "2.4G",
                **reading,
            })
        else:
            errors.append({"id": f"{vid:04x}:{pid:04x}", "name": name, "reason": reading.get("reason")})
    now = time.time()
    return {
        "ok": bool(devices),
        "updated": int(now),
        "devices": devices,
        "offline": errors,
        "bridge": "mchose-g98v3-battery 1.0.0",
    }


def cached_collect() -> dict:
    with _lock:
        if _cache["payload"] is not None and time.time() - _cache["at"] < CACHE_SECONDS:
            return _cache["payload"]
        payload = collect()
        if payload["ok"]:
            _cache["at"], _cache["payload"] = time.time(), payload
        return payload


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):  # 保持安静
        pass

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/status"):
                body = json.dumps(cached_collect(), ensure_ascii=False).encode("utf-8")
                self._send(200, body, "application/json; charset=utf-8")
            elif path == "/diag":
                self._send(200, json.dumps(collect(), ensure_ascii=False, indent=1).encode("utf-8"),
                           "application/json; charset=utf-8")
            else:
                self._send(404, b'{"error":"not found"}', "application/json; charset=utf-8")
        except Exception:
            log("request failed:\n" + traceback.format_exc())
            try:
                self._send(500, b'{"ok":false,"error":"bridge error"}', "application/json; charset=utf-8")
            except Exception:
                pass


def log(msg: str):
    """pythonw 没有控制台，异常只能落到文件里。"""
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


def main():
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError as exc:
        log(f"start failed on {HOST}:{PORT}: {exc}")
        raise
    log(f"listening on http://{HOST}:{PORT}/status")
    try:
        server.serve_forever()
    except Exception:
        log("crashed:\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
