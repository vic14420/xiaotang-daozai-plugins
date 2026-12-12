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
# 唯一放行的设备：迈从 G98 V3 的 2.4G 接收器及其厂商集合。
# 任何不匹配 VID/PID/接口/厂商集合的设备都不会被打开，更不会收到报文。
TARGET_VID, TARGET_PID = 0x3837, 0x1015
TARGET_USAGE_PAGE, TARGET_USAGE, TARGET_INTERFACE = 0xFF80, 0x01, 2
REPORT_ID = 0x4D
CMD_BATTERY = 0x0904
REPORT_SIZE = 64
CACHE_SECONDS = 4
ATTEMPTS = 3
READ_TIMEOUT_MS = 120
CHARGING = {0: "no-charge", 1: "charging", 2: "full"}

_lock = threading.Lock()
# 缓存寿命用单调时钟计算：系统时间被往回调整时，缓存不会被当成永远新鲜
_cache = {"mono": float("-inf"), "at": 0.0, "payload": None}
_last_sample = {"at": 0}  # 最近一次真正读到数据的时刻（墙钟，用于展示）
_last_device: dict = {}   # 最近一次成功读到的设备快照，用于键盘休眠时继续展示


def build_frame(command: int, data: bytes = b"", seq: int = 0) -> bytes:
    body = [0x01, 0x03, len(data), command & 0xFF, (command >> 8) & 0xFF, 0x00, seq & 0xFF]
    body += list(data)
    xor = 0
    for b in body[1:]:
        xor ^= b
    frame = bytes([REPORT_ID] + body + [xor & 0xFF])
    return frame + bytes(REPORT_SIZE - len(frame))


def parse_reply(buf) -> dict | None:
    """按 报告ID / 版本 / 命令 / 长度 / 电量范围 判定，不校验校验和。

    实测回包的校验和是「版本..数据」的异或（含 version），与驱动侧
    「flags..数据」的算法差一个 version 字节；两种口径都出现过，
    为避免版本差异导致误拒，这里只做结构校验。
    """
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
            "charging": state == 1}


def is_target(entry: dict) -> bool:
    """只有这台接收器的这个集合会被打开。其余设备一律跳过，不发任何报文。"""
    return (
        entry.get("vendor_id") == TARGET_VID
        and entry.get("product_id") == TARGET_PID
        and entry.get("usage_page") == TARGET_USAGE_PAGE
        and entry.get("usage") == TARGET_USAGE
        and entry.get("interface_number") == TARGET_INTERFACE
    )


def target_collections():
    # 枚举时就带上 VID/PID，缩小到本机型；再用 is_target 复核接口与厂商集合。
    return [d for d in hid.enumerate(TARGET_VID, TARGET_PID) if is_target(d)]


def describe_targets():
    """只做枚举，不打开设备、不发报文，供 /diag 使用。"""
    return [{
        "path": d.get("path", b"").decode(errors="replace") if isinstance(d.get("path"), bytes) else d.get("path"),
        "vid": f"{d['vendor_id']:04x}",
        "pid": f"{d['product_id']:04x}",
        "usage_page": f"{d['usage_page']:04x}",
        "usage": f"{d['usage']:02x}",
        "interface": d.get("interface_number"),
    } for d in target_collections()]


def read_device(entry: dict) -> dict:
    if not is_target(entry):
        return {"online": False, "code": "skipped", "reason": "非目标设备，已跳过"}
    dev = hid.device()
    try:
        dev.open_path(entry["path"])
    except (OSError, IOError) as exc:
        return {"online": False, "code": "open-failed", "reason": f"打开失败：{exc}"}
    try:
        dev.set_nonblocking(1)
        frame = build_frame(CMD_BATTERY)
        for _ in range(ATTEMPTS):
            try:
                sent = dev.write(frame)
            except (OSError, ValueError) as exc:
                return {"online": False, "code": "write-failed", "reason": f"发送失败：{exc}"}
            if sent != REPORT_SIZE:
                return {"online": False, "code": "write-failed", "reason": f"报文被截断：{sent}/{REPORT_SIZE}"}
            deadline = time.time() + 0.3
            while time.time() < deadline:
                try:
                    resp = dev.read(REPORT_SIZE, timeout_ms=READ_TIMEOUT_MS)
                except (OSError, ValueError):
                    break
                got = parse_reply(resp) if resp else None
                if got:
                    return {"online": True, **got}
        return {"online": False, "code": "no-answer", "reason": "设备没有回应（键盘可能休眠）"}
    finally:
        try:
            dev.close()
        except Exception:
            pass


def collect() -> dict:
    devices, errors = [], []
    targets = target_collections()
    if not targets:
        errors.append({"id": f"{TARGET_VID:04x}:{TARGET_PID:04x}", "name": "迈从 G98 V3 接收器",
                       "code": "not-connected", "reason": "没有枚举到接收器"})
    for entry in targets:
        name = (entry.get("product_string") or "").strip() or "迈从 G98 V3 2.4G"
        reading = read_device(entry)
        if reading.get("online"):
            snapshot = {
                "id": f"{TARGET_VID:04x}:{TARGET_PID:04x}",
                "name": name,
                "kind": "keyboard",
                "link": "2.4G",
                **reading,
                "stale": False,
            }
            devices.append(snapshot)
            _last_device.clear()
            _last_device.update(snapshot)
        else:
            errors.append({"id": f"{TARGET_VID:04x}:{TARGET_PID:04x}", "name": name,
                           "code": reading.get("code"), "reason": reading.get("reason")})
            # 接收器还在，只是这一轮没回应（键盘休眠等）：继续给出上次读数并标 stale，
            # 避免宿主把常驻位当"离线"撤下，导致电量条忽隐忽现
            if _last_device:
                devices.append({**_last_device, "stale": True})
    now = int(time.time())
    fresh = [d for d in devices if not d.get("stale")]
    if fresh:
        _last_sample["at"] = now
    return {
        "ok": bool(devices),
        "fresh": bool(fresh),
        "updated": now,                          # 本次采集时刻
        "sampled": _last_sample["at"] or None,   # 最近一次真正读到数据的时刻，供插件判断新旧
        "devices": devices,
        "offline": errors,
        "bridge": "mchose-g98v3-battery 1.0.0",
    }


def peek_cache() -> dict | None:
    """只读缓存，绝不触发采集；缓存为空时返回 None。供 /diag 使用。"""
    with _lock:
        return _cache["payload"]


def cached_collect() -> dict:
    """所有结果都缓存（失败也缓存），失败时的重试间隔由 CACHE_SECONDS 决定。

    不缓存失败会导致键盘休眠时每个请求都去打 3 次报文，既吵设备也占线程。
    寿命按 time.monotonic() 计算：墙钟被往回拨时，缓存不会因为"差值是负数"而永不过期。
    """
    with _lock:
        if _cache["payload"] is not None and time.monotonic() - _cache["mono"] < CACHE_SECONDS:
            return _cache["payload"]
        payload = collect()
        _cache["mono"], _cache["at"], _cache["payload"] = time.monotonic(), time.time(), payload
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
                # 只回放缓存 + 枚举结果：不打开设备、不发报文，也不触发采集
                payload = {
                    "target": {
                        "vid": f"{TARGET_VID:04x}", "pid": f"{TARGET_PID:04x}",
                        "usage_page": f"{TARGET_USAGE_PAGE:04x}", "usage": f"{TARGET_USAGE:02x}",
                        "interface": TARGET_INTERFACE,
                    },
                    "matched": describe_targets(),
                    "status": peek_cache(),          # 无缓存时为 null，绝不现场查询
                    "cachedAt": int(_cache["at"]) or None,
                    "log": LOG_PATH,
                }
                self._send(200, json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"),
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
    """pythonw 没有控制台，异常只能落到文件里。超过 256 KiB 就轮换一次。"""
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 256 * 1024:
            os.replace(LOG_PATH, LOG_PATH + ".1")
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass


class ExclusiveServer(ThreadingHTTPServer):
    # 同一端口只允许一个实例绑定：避免第二个进程"假成功"后请求被旧进程接走
    allow_reuse_address = False


def main():
    try:
        server = ExclusiveServer((HOST, PORT), Handler)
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
