"""开发期启动器：把 src 加入搜索路径后启动界面。

用法：python app.py
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))

from laserbridge.main import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
