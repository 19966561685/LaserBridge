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


_MUTEX_HANDLE = None          # 具名互斥量句柄，进程退出时由系统自动释放
MUTEX_NAME = "LaserBridge_PLC_SingleInstance"


def acquire_single_instance() -> bool:
    """Windows 具名互斥量：同一台机器只允许一个实例。

    返回 False 表示已经有一个在运行。句柄必须留着（放全局），
    一旦被回收锁就释放了；进程崩溃时系统也会自动释放，不会像锁文件那样留下僵尸。
    """
    global _MUTEX_HANDLE
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        _MUTEX_HANDLE = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return ctypes.get_last_error() != 183      # ERROR_ALREADY_EXISTS
    except Exception:  # noqa: BLE001  非 Windows 或调用失败时放行，别把人挡在门外
        return True


def main() -> int:
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )
    app = QApplication(sys.argv)
    app.setApplicationName("LaserBridge")
    app.setFont(QFont("Microsoft YaHei UI", 16))

    icon_file = resource_path("assets/app.ico")
    if icon_file.exists():
        app.setWindowIcon(QIcon(str(icon_file)))

    if not acquire_single_instance():
        QMessageBox.information(
            None,
            "软件已在运行",
            "LaserBridge 已经打开了，请不要重复启动。\n\n"
            "请切换到已运行的窗口（任务栏上找一下）。",
        )
        return 0

    cfg = load_config()
    bus = Bus()
    logger = setup_logging(bus)
    logger.info("=" * 60)
    logger.info("程序启动 %s，配置文件：%s", "v3.5", app_dir() / "config" / "config.json")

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
