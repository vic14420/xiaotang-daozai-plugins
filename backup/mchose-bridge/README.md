# 桥接服务备份（mchose_bridge.py）

这是岛仔插件 `mchose.g98v3-battery` 的本机桥接服务备份。插件本体在 `plugin/mchose-g98v3-battery`
分支的 `plugins/mchose.g98v3-battery/` 下（或已合并进上游 main）。

- `mchose_bridge.py`：读迈从 G98 V3 接收器（USB `3837:1015`）HID，暴露 `http://127.0.0.1:17359/status`
- `start_bridge.bat`：双击启动（无窗口），需先装 Python 与 `pip install hidapi`
- `恢复步骤.md`：换机 / 重装后的完整恢复流程

只发送一条只读 `getBattery` 查询（报告 ID `0x4D`，命令 `0x0904`），不写设备配置。
