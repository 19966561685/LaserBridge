"""日志：文件按天滚动 + 转发到界面。"""

from __future__ import annotations

import logging
from logging.handlers import TimedRotatingFileHandler

from .config import app_dir

_LEVEL_TEXT = {
    "DEBUG": "调试",
    "INFO": "信息",
    "WARNING": "警告",
    "ERROR": "错误",
    "CRITICAL": "严重",
}


class QtSignalHandler(logging.Handler):
    """把日志推给界面总线（跨线程由 Qt 排队处理）。"""

    def __init__(self, bus) -> None:
        super().__init__()
        self.bus = bus

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record)
            self.bus.log.emit(record.levelname, text)
        except Exception:  # noqa: BLE001
            pass


def setup_logging(bus=None) -> logging.Logger:
    log_dir = app_dir() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger("laserbridge")
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.propagate = False

    fmt_file = logging.Formatter(
        "%(asctime)s.%(msecs)03d [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    fh = TimedRotatingFileHandler(
        log_dir / "laserbridge.log", when="midnight", backupCount=30, encoding="utf-8"
    )
    fh.setFormatter(fmt_file)
    root.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%H:%M:%S"))
    root.addHandler(sh)

    if bus is not None:
        qh = QtSignalHandler(bus)
        qh.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
        root.addHandler(qh)

    return root
