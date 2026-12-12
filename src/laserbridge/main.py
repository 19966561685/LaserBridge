"""程序入口。"""

from __future__ import annotations

import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import QApplication, QMessageBox

from .config import app_dir, load_config, resource_path
from .logging_setup import setup_logging
from .state import Bus
from .ui.main_window import MainWindow


def main() -> int:
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("LaserBridge")
    app.setFont(QFont("Microsoft YaHei UI", 9))

    icon_file = resource_path("assets/app.ico")
    if icon_file.exists():
        app.setWindowIcon(QIcon(str(icon_file)))

    cfg = load_config()
    bus = Bus()
    logger = setup_logging(bus)
    logger.info("=" * 60)
    logger.info("程序启动，配置文件：%s", app_dir() / "config" / "config.json")

    try:
        window = MainWindow(cfg, bus, logger)
    except Exception as exc:  # noqa: BLE001
        logger.exception("界面初始化失败")
        QMessageBox.critical(None, "启动失败", f"{exc}")
        return 1

    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
