"""展示界面：只读大字号看板（车间巡视用，不能改任何参数）。

布局与参数界面一致（PLC / 打印变量 / 产品参数 / 激光机 / 日志），
但只显示关键数值；设备状态用红绿色块，远距离也能一眼看出好坏。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont
from PySide6.QtWidgets import (
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

LABEL_FONT = QFont("Microsoft YaHei UI", 16)
VALUE_FONT = QFont("Microsoft YaHei UI", 30)
VALUE_FONT.setBold(True)
BIG_FONT = QFont("Microsoft YaHei UI", 44)
BIG_FONT.setBold(True)
NAME_FONT = QFont("Microsoft YaHei UI", 19)
NAME_FONT.setBold(True)

# 状态 -> (中文, 背景色, 前景色)
STATE_STYLE = {
    "就绪": ("就绪", "#1e8e3e", "#ffffff"),
    "打标中": ("打标中", "#1a73e8", "#ffffff"),
    "连接中": ("连接中", "#f9ab00", "#202124"),
    "故障": ("故障", "#d93025", "#ffffff"),
    "离线": ("离线", "#9aa0a6", "#ffffff"),
    "未连接": ("未连接", "#9aa0a6", "#ffffff"),
}


def _pill(text: str, bg: str, fg: str = "#ffffff") -> QLabel:
    lab = QLabel(text)
    lab.setAlignment(Qt.AlignCenter)
    lab.setFont(LABEL_FONT)
    lab.setStyleSheet(
        f"background:{bg}; color:{fg}; border-radius:8px; padding:6px 14px; font-weight:600;"
    )
    lab.setMinimumHeight(44)
    return lab


class DisplayView(QWidget):
    """展示界面本体。所有更新方法都由主窗口的状态信号驱动。"""

    def __init__(self, cfg: dict, parent=None) -> None:
        super().__init__(parent)
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(12)

        # ---------------- PLC 状态 ----------------
        plc_box = QGroupBox("PLC 状态")
        plc_row = QHBoxLayout()
        plc_row.setSpacing(20)
        self.pill_plc = _pill("未连接", "#9aa0a6")
        self.pill_hb = _pill("停滞", "#d93025")     # 心跳只显示“正常/停滞”，不显示计数
        self.v_joint = self._value("0")
        self.v_print = self._value("0")
        self.v_reset = self._value("0")
        for title, widget in (("PLC", self.pill_plc), ("心跳", self.pill_hb),
                              ("接头信号", self.v_joint), ("打印信号", self.v_print),
                              ("复位请求", self.v_reset)):
            cell = QVBoxLayout()
            cell.setSpacing(2)
            cap = QLabel(title)
            cap.setFont(LABEL_FONT)
            cap.setStyleSheet("color: palette(mid);")
            cell.addWidget(cap)
            cell.addWidget(widget)
            plc_row.addLayout(cell, 1)
        plc_box.setLayout(plc_row)
        root.addWidget(plc_box)

        # ---------------- 打印变量 ----------------
        var_box = QGroupBox("打印变量")
        var_row = QHBoxLayout()
        var_row.setSpacing(40)
        self.v_s1 = QLabel("0000")
        self.v_s1.setFont(BIG_FONT)
        self.v_s2 = QLabel("0000")
        self.v_s2.setFont(BIG_FONT)
        for title, widget, color in (("S1 棒号", self.v_s1, "#1a73e8"),
                                     ("S2 流水号", self.v_s2, "#d93025")):
            widget.setStyleSheet(f"color:{color};")
            cell = QVBoxLayout()
            cell.setSpacing(0)
            cap = QLabel(title)
            cap.setFont(LABEL_FONT)
            cap.setStyleSheet("color: palette(mid);")
            cell.addWidget(cap)
            cell.addWidget(widget)
            var_row.addLayout(cell, 1)
        var_box.setLayout(var_row)
        root.addWidget(var_box)

        # ---------------- 产品参数 ----------------
        par_box = QGroupBox("产品参数")
        par_row = QHBoxLayout()
        par_row.setSpacing(40)
        self.v_comp = self._value("0")
        self.v_interval = self._value("0")
        for title, widget in (("棒号补偿脉冲", self.v_comp), ("打码间隔脉冲", self.v_interval)):
            cell = QVBoxLayout()
            cell.setSpacing(0)
            cap = QLabel(title)
            cap.setFont(LABEL_FONT)
            cap.setStyleSheet("color: palette(mid);")
            cell.addWidget(cap)
            cell.addWidget(widget)
            par_row.addLayout(cell, 1)
        par_box.setLayout(par_row)
        root.addWidget(par_box)

        # ---------------- 激光机 ----------------
        dev_box = QGroupBox("激光机")
        dev_row = QHBoxLayout()
        dev_row.setSpacing(18)
        self.dev_names: list[QLabel] = []
        self.dev_enabled: list[QLabel] = []
        self.dev_states: list[QLabel] = []
        for index, dcfg in enumerate(cfg.get("devices", [])):
            block = QGroupBox()          # 名字下面单独显示，避免和分组标题重复
            blk = QHBoxLayout()
            blk.setSpacing(12)
            name = QLabel(dcfg.get("name", f"激光机{index + 1}"))
            name.setFont(NAME_FONT)
            enabled = QLabel("已启用")
            enabled.setFont(LABEL_FONT)
            state = _pill("未连接", "#9aa0a6")
            state.setMinimumHeight(52)
            # 三个子控件都允许被压窄：否则两块并排会把整页撑出横向滚动，
            # 连带把 PLC 行第 5 格挤到屏幕外（看起来像“少了参数”）。
            # 给最小宽度，避免被压成 0（曾出现设备块整个空掉）
            name.setMinimumWidth(76)
            enabled.setMinimumWidth(58)
            state.setMinimumWidth(96)
            for widget in (name, enabled):
                widget.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
            state.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
            blk.addWidget(name)
            blk.addWidget(enabled)
            blk.addStretch(1)
            blk.addWidget(state)
            block.setLayout(blk)
            self.dev_names.append(name)
            self.dev_enabled.append(enabled)
            self.dev_states.append(state)
            dev_row.addWidget(block, 1)
        dev_box.setLayout(dev_row)
        root.addWidget(dev_box)

        # ---------------- 日志（最新在最上方） ----------------
        log_box = QGroupBox("日志")
        log_layout = QVBoxLayout(log_box)
        log_layout.setContentsMargins(6, 4, 6, 6)
        self.log = QListWidget()
        self.log.setFont(LABEL_FONT)
        self.log.setWordWrap(True)
        self.log.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.log.setMinimumWidth(0)
        self.log.setStyleSheet(
            "QListWidget{border:none; background:transparent;}"
            "QListWidget::item{padding:3px 4px; border-bottom:1px solid palette(midlight);}"
        )
        log_layout.addWidget(self.log, 1)
        root.addWidget(log_box, 1)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    # ------------------------------------------------------------ 内部
    @staticmethod
    def _value(text: str) -> QLabel:
        lab = QLabel(text)
        lab.setFont(VALUE_FONT)
        # 允许被压窄 + 不换行：数值再大也只会缩字号，不会顶到隔壁格子造成重叠
        lab.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        lab.setMinimumWidth(0)
        lab.setWordWrap(False)
        return lab

    @staticmethod
    def _set_num(label: QLabel, text: str, base_pt: int) -> None:
        """按位数自动缩字号：4 位内用满字号，5~6 位降一档，7 位以上再降。

        展示页的格子宽度是均分的，PLC 计数（DINT）可能到 10 位，不缩字号就会撞到相邻格。
        """
        label.setText(text)
        n = len(text)
        if n <= 4:
            pt = base_pt
        elif n <= 6:
            pt = max(12, int(base_pt * 0.78))
        else:
            pt = max(11, int(base_pt * 0.6))
        font = QFont(label.font())
        font.setPointSize(pt)
        font.setBold(True)
        label.setFont(font)

    # ------------------------------------------------------------ 对外刷新
    def set_plc(self, snapshot) -> None:
        online = bool(snapshot.plc_online)
        label, bg, fg = ("已连接", "#1e8e3e", "#ffffff") if online else ("未连接", "#d93025", "#ffffff")
        self.pill_plc.setText(label)
        self.pill_plc.setStyleSheet(
            f"background:{bg}; color:{fg}; border-radius:8px; padding:6px 14px; font-weight:600;"
        )
        # 心跳只看“有没有在跳”，不显示计数（计数是 16 位，位数变化会让格子跳动）
        if snapshot.plc_heartbeat_ok:
            self.pill_hb.setText("正常")
            self.pill_hb.setStyleSheet(
                "background:#1e8e3e; color:#ffffff; border-radius:8px;"
                " padding:6px 14px; font-weight:600;"
            )
        else:
            self.pill_hb.setText("停滞")
            self.pill_hb.setStyleSheet(
                "background:#d93025; color:#ffffff; border-radius:8px;"
                " padding:6px 14px; font-weight:600;"
            )
        self._set_num(self.v_joint, str(snapshot.joint_seq), 30)
        self._set_num(self.v_print, str(snapshot.print_seq), 30)
        self.v_reset.setText("请求中" if snapshot.reset_req else "无")

    def set_vars(self, snapshot, pad_width: int = 4) -> None:
        from .. import registers as R

        # 打印变量恒为 pad_width 位（默认 4），仍走一次自适应，配置改成更大位数也不会溢出
        self._set_num(self.v_s1, R.format_var(snapshot.s1, pad_width), 44)
        self._set_num(self.v_s2, R.format_var(snapshot.s2, pad_width), 44)

    def set_params(self, interval: int, compensation: int) -> None:
        # 参数范围 0~1,000,000（最多 7 位），同样按位数缩字号
        self._set_num(self.v_interval, str(interval), 30)
        self._set_num(self.v_comp, str(compensation), 30)

    def set_device(self, index: int, enabled: bool, state: str) -> None:
        if not (0 <= index < len(self.dev_states)):
            return
        self.dev_enabled[index].setText("已启用" if enabled else "未启用")
        self.dev_enabled[index].setStyleSheet(
            "color:#1e8e3e;" if enabled else "color:#d93025;"
        )
        if not enabled:
            text, bg, fg = "未启用", "#9aa0a6", "#ffffff"
        else:
            text, bg, fg = STATE_STYLE.get(state, (state or "-", "#9aa0a6", "#ffffff"))
        self.dev_states[index].setText(text)
        self.dev_states[index].setStyleSheet(
            f"background:{bg}; color:{fg}; border-radius:8px; padding:6px 14px; font-weight:600;"
        )

    def push_log(self, level: str, text: str) -> None:
        item = QListWidgetItem(text)
        item.setFont(LABEL_FONT)
        if level in ("ERROR", "WARNING"):
            item.setForeground(QColor("#d93025" if level == "ERROR" else "#b06000"))
        self.log.insertItem(0, item)          # 最新在最上方
        while self.log.count() > 200:
            self.log.takeItem(self.log.count() - 1)
        self.log.scrollToTop()
