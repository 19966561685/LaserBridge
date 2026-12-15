"""配置读写。配置文件放在程序目录下的 config/config.json。"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

DEFAULT_CONFIG: dict = {
    "plc": {
        "host": "192.168.2.1",
        "port": 502,
        "unit_id": 1,
        "poll_ms": 50,
        "timeout_ms": 1000,
        "heartbeat_timeout_s": 2.5,
    },
    "variables": {
        "s1": 1,
        "s2": 1,
        "pad_width": 4,
    },
    "print": {
        "send_timeout_s": 1.5,
        "order": "send_first",
        "max_catchup": 10,
    },
    "params": {
        "interval_pulses": 0,
        "compensation_pulses": 0,
    },
    "devices": [
        {
            "name": "激光机1",
            "enabled": True,
            "transport": "serial",
            "port": "COM1",
            "baudrate": 19200,
            "framing": "8N1",
            "timeout_ms": 800,
            "retries": 2,
        },
        {
            "name": "激光机2",
            "enabled": True,
            "transport": "serial",
            "port": "COM2",
            "baudrate": 19200,
            "framing": "8N1",
            # 这台是 7320 老机型，协议在代码里写死，界面不暴露
            "protocol": "vj7320",
            "legacy_ack": False,     # 7320 连发时只回一条 VOK，默认不等应答
            "legacy_gap_ms": 30,
            "timeout_ms": 800,
            "retries": 2,
        },
    ],
}


def app_dir() -> Path:
    """打包成 exe 后返回 exe 所在目录，开发时返回项目根目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def config_path() -> Path:
    return app_dir() / "config" / "config.json"


def resource_path(rel: str) -> Path:
    """打包后从 _MEIPASS 取资源，开发时从项目根目录取。"""
    if hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / rel
    return app_dir() / rel


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def load_config() -> dict:
    path = config_path()
    if not path.exists():
        save_config(DEFAULT_CONFIG)
        return json.loads(json.dumps(DEFAULT_CONFIG))
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return json.loads(json.dumps(DEFAULT_CONFIG))
    merged = _merge(DEFAULT_CONFIG, data)
    devices = data.get("devices")
    if isinstance(devices, list) and len(devices) >= 1:
        merged["devices"] = [_merge(DEFAULT_CONFIG["devices"][i % 2], d) for i, d in enumerate(devices)]
    return merged


def save_config(cfg: dict) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
