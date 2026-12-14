"""程序入口。"""

from __future__ import annotations

import os
import sys

# 允许“直接运行本文件”（VS Code 里对 main.py 按 F5、或 python src/laserbridge/main.py）。
# main.py 属于 laserbridge 包，里面的 import 用的是相对导入（from .config import ...），
# 必须有包上下文；直接当脚本跑时 __package__ 为空，这里补上并把 src 加进搜索路径。
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    __package__ = "laserbridge"

from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import QFont, QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from .config import app_dir, load_config, resource_path  # noqa: E402
from .logging_setup import setup_logging  # noqa: E402
from .state import Bus  # noqa: E402
from .ui.main_window import MainWindow  # noqa: E402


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
    logger.info("程序启动 %s，配置文件：%s", "v3.0", app_dir() / "config" / "config.json")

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
