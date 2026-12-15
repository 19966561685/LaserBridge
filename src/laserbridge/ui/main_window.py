"""主界面（PySide6）。"""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QGuiApplication, QIcon, QIntValidator
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from .. import registers as R
from ..config import resource_path, save_config
from ..coordinator import PrintCoordinator
from ..device import DeviceState, LaserDevice
from ..jobs import make_setvars_job
from ..plc_link import PlcLink
from .display_view import DisplayView
from .port_combo import combo_port, populate_port_combo

APP_VERSION = "v3.5"

def clean_dev_name(text: str, index: int) -> str:
    """只留纯名字：历史配置里被写入过 `· VJxxxx` 后缀，去掉并按序号兜底。"""
    base = str(text or "").split("·")[0].split("·")[0].strip()
    return base or f"激光机{index + 1}"


def fit_window_size(avail_w: int, avail_h: int) -> tuple[int, int]:
    """按屏幕可用区域算窗口尺寸：优先 1620×940，但不能超出屏幕（1080p+缩放时逻辑尺寸会很小）。"""
    w = min(1620, max(900, int(avail_w * 0.94)))
    h = min(940, max(560, int(avail_h * 0.92)))
    return min(w, avail_w), min(h, avail_h)


def spread_row(row: QHBoxLayout, groups: list[list]) -> None:
    """把若干组控件在整行里平均分布并居中（两端留等量空白）。"""
    row.addStretch(1)
    for group in groups:
        box = QHBoxLayout()
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(8)
        for widget in group:
            box.addWidget(widget)
        row.addLayout(box)
        row.addStretch(1)


STATE_COLOR = {
    DeviceState.OFFLINE: "#9aa0a6",
    DeviceState.CONNECTING: "#f9ab00",
    DeviceState.READY: "#1e8e3e",
    DeviceState.BUSY: "#1a73e8",
    DeviceState.ERROR: "#d93025",
}


class CounterDialog(QDialog):
    """计数器校正：把 PLC 里的接头/打印信号计数改成指定值。"""

    def __init__(self, joint: int, print_seq: int, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("计数器校正")
        self.setModal(True)

        self.spin_joint = QSpinBox()
        self.spin_joint.setRange(0, 2_000_000_000)
        self.spin_joint.setValue(int(joint))
        self.spin_print = QSpinBox()
        self.spin_print.setRange(0, 2_000_000_000)
        self.spin_print.setValue(int(print_seq))

        self.chk_reset = QCheckBox("同时把 S1 / S2 重置为 0001")
        self.chk_reset.setChecked(False)

        form = QFormLayout()
        form.addRow("接头信号计数", self.spin_joint)
        form.addRow("打印信号计数", self.spin_print)
        form.addRow("", self.chk_reset)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("写入")
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def values(self) -> tuple[int, int, bool]:
        return self.spin_joint.value(), self.spin_print.value(), self.chk_reset.isChecked()


class DevicePanel(QGroupBox):
    def __init__(self, index: int, cfg: dict) -> None:
        super().__init__()
        self.index = index
        self.legacy = str(cfg.get("protocol") or ("vj7320" if index == 1 else "ultimate")) == "vj7320"
        name = cfg.get("name", f"激光机{index + 1}")
        # 标题带型号后缀，但配置里只存纯名字，否则自动生效时会把后缀写回去、越叠越长
        self.base_name = clean_dev_name(name, index)
        self.setTitle(f"{self.base_name}  ·  {'VJ7320' if self.legacy else 'VJ7739'}")


        self.enable = QCheckBox("启用本设备")
        self.enable.setChecked(bool(cfg.get("enabled", True)))

        # 界面上不再暴露“链路”：现场只有串口。仿真仍可通过 config 里 "transport": "socket" 切换
        self.transport_kind = str(cfg.get("transport", "serial"))

        self.port = QComboBox()
        self.port.setEditable(True)
        self.port.setMinimumWidth(340)
        populate_port_combo(self.port, str(cfg.get("port", "COM1")))
        self.btn_port_refresh = QPushButton("刷新")
        self.btn_port_refresh.setFixedWidth(52)
        self.btn_port_refresh.setToolTip("重新扫描系统串口（插拔 USB 转串口后点这里）")
        self.btn_port_refresh.clicked.connect(
            lambda: populate_port_combo(self.port, combo_port(self.port))
        )
        port_row = QHBoxLayout()
        port_row.setSpacing(6)
        port_row.addWidget(self.port, 1)
        port_row.addWidget(self.btn_port_refresh)

        self.baud = QSpinBox()
        self.baud.setRange(1200, 115200)
        self.baud.setSingleStep(600)
        self.baud.setValue(int(cfg.get("baudrate", 19200)))
        self.baud.setMinimumWidth(170)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight)
        form.setVerticalSpacing(4)
        form.setHorizontalSpacing(8)
        form.addRow("启用", self.enable)
        form.addRow("端口", port_row)

        self.framing = QComboBox()
        self.framing.addItems(["8N1", "7E1", "8E1", "7O1"])
        self.framing.setCurrentText(str(cfg.get("framing", "8N1")))
        self.framing.setMinimumWidth(150)
        self.framing.setToolTip("数据位/校验/停止位。Videojet 有些出厂是 7E1，默认 8N1")
        if self.legacy:
            self.framing.setCurrentText("8N1")
            self.framing.setEnabled(False)
            self.framing.setToolTip("7320 老机型按现场配置固定 19200-8N1，不可改")
        baud_framing = QHBoxLayout()
        baud_framing.setSpacing(6)
        baud_framing.addWidget(QLabel("波特率"))
        baud_framing.addWidget(self.baud, 1)
        baud_framing.addSpacing(10)
        baud_framing.addWidget(QLabel("帧格式"))
        baud_framing.addWidget(self.framing, 1)
        form.addRow(baud_framing)

        self.lamp = QLabel("●")
        self.lamp.setFont(QFont("Segoe UI", 22))
        self.lamp.setStyleSheet(f"color:{STATE_COLOR[DeviceState.OFFLINE]};")
        self.state_text = QLabel(DeviceState.OFFLINE)
        self.state_text.setStyleSheet("font-weight:500;")
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setStyleSheet("color: palette(mid);")

        lamp_row = QHBoxLayout()
        lamp_row.addWidget(self.lamp)
        lamp_row.addWidget(self.state_text, 1)

        self.diag = QLabel("连续失败 0 次")
        self.diag.setStyleSheet("color: palette(mid);")

        layout = QVBoxLayout()
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(4)
        layout.addLayout(form)
        layout.addLayout(lamp_row)
        layout.addWidget(self.detail)
        layout.addWidget(self.diag)
        self.setLayout(layout)

    def set_state(self, state: str, detail: str) -> None:
        self.lamp.setStyleSheet(f"color:{STATE_COLOR.get(state, '#9aa0a6')};")
        self.state_text.setText(state)
        self.detail.setText(detail or "")

    def set_diag(self, text: str) -> None:
        self.diag.setText(text)

    def read_cfg(self) -> dict:
        return {
            "name": self.base_name,
            "enabled": self.enable.isChecked(),
            "transport": self.transport_kind,
            "port": combo_port(self.port),
            "baudrate": self.baud.value(),
            "framing": self.framing.currentText(),
            "timeout_ms": 800,
            "retries": 2,
        }


class MainWindow(QMainWindow):
    def __init__(self, cfg: dict, bus, logger) -> None:
        super().__init__()
        self.cfg = cfg
        self.bus = bus
        self.log = logger
        self.setWindowTitle(f"PLC 激光打标控制软件  {APP_VERSION}")
        icon_file = resource_path("assets/app.ico")
        if icon_file.exists():
            self.setWindowIcon(QIcon(str(icon_file)))
        self.setMinimumSize(900, 560)
        screen = QGuiApplication.primaryScreen()
        geo = screen.availableGeometry() if screen is not None else None
        if geo is not None:
            # 以“可用区域”为准，不用固定像素：1080p 且 150%/175% 缩放时逻辑尺寸只有 ~1000×600
            w, h = fit_window_size(geo.width(), geo.height())
        else:
            w, h = 1280, 800
        self.resize(w, h)
        if geo is not None:
            self.move(geo.center() - self.rect().center())
        self._last_state = None
        self._start_ts = time.monotonic()
        self._split_ready = False

        self._build_ui(cfg)
        self._wire_bus()

        from ..state import StateStore, MachineState

        self.store = StateStore(
            MachineState(
                s1=int(cfg["variables"]["s1"]),
                s2=int(cfg["variables"]["s2"]),
                sending=True,
            )
        )
        self.devices = [
            LaserDevice(i, clean_dev_name(d.get("name", ""), i), d, bus, logger)
            for i, d in enumerate(cfg["devices"])
        ]
        for dev in self.devices:
            dev.start()

        # 启动即自动连接 PLC，界面上不再提供断开按钮
        self.wake_event = threading.Event()
        self.plc = PlcLink(cfg["plc"], bus, self.store, logger)
        self.plc.wake_event = self.wake_event
        self.plc.set_params(
            int(cfg.get("params", {}).get("interval_pulses", 0)),
            int(cfg.get("params", {}).get("compensation_pulses", 0)),
        )
        self.plc.start()
        logger.info("正在连接 PLC %s:%s ...", cfg["plc"]["host"], cfg["plc"]["port"])

        self.coord = PrintCoordinator(
            self.devices, self.store, bus, logger, cfg["print"], pad_width=self.pad_width,
            wake_event=self.wake_event,
        )
        # 复位请求是电平式：协调器处理完回调这里，把 PLC 那边的 1 清回 0
        self.coord.reset_clear = lambda: bool(self.plc is not None and self.plc.clear_reset())
        self.coord.start()
        self._refresh_enable_mask()

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._refresh)
        self.timer.start(300)
        self.page_display.set_params(
            int(cfg.get("params", {}).get("interval_pulses", 0)),
            int(cfg.get("params", {}).get("compensation_pulses", 0)),
        )
        for index, dev in enumerate(self.devices):
            self.page_display.set_device(index, dev.enabled, dev.state)

        self._apply_timers: dict[int, QTimer] = {}
        for index, (panel, dev) in enumerate(zip(self.panels, self.devices)):
            # 改端口/波特率/帧格式/链路后自动重连（省得忘了点“保存配置并重连”）
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda i=index: self._apply_device_cfg(i))
            self._apply_timers[index] = timer
            panel.baud.valueChanged.connect(lambda _=0, i=index: self._schedule_apply(i))
            panel.framing.currentTextChanged.connect(lambda _=None, i=index: self._schedule_apply(i))
            panel.port.activated.connect(lambda _=0, i=index: self._schedule_apply(i))
            line = panel.port.lineEdit()
            if line is not None:
                line.editingFinished.connect(lambda i=index: self._schedule_apply(i))
            # 启用开关立即生效，不等“保存配置”
            panel.enable.toggled.connect(lambda checked, d=dev: self._set_enabled(d, checked))

    def _set_enabled(self, dev: LaserDevice, checked: bool) -> None:
        dev.enabled = checked
        self.log.info("%s %s", dev.name, "已启用" if checked else "已停用")
        self._refresh_enable_mask()
        self.page_display.set_device(dev.index, checked, dev.state)

    def _refresh_enable_mask(self) -> None:
        """把两台激光机的启用状态合成一个值回写给 PLC（VW1038）：0/1/2/3。"""
        mask = 0
        for index, panel in enumerate(self.panels):
            if panel.enable.isChecked():
                mask |= 1 << index
        self.store.update(enable_mask=mask)

    # ---------------------------------------------------------------- 界面
    def _build_ui(self, cfg: dict) -> None:
        self.page_display = DisplayView(cfg)
        self.display_host = self._wrap_scroll(self.page_display)
        self.page_param = self._build_param_page(cfg)

        self.stack = QStackedWidget()
        self.stack.addWidget(self.display_host)
        self.stack.addWidget(self.page_param)
        self.setCentralWidget(self.stack)

        self.setStyleSheet(
            "QGroupBox{border:1px solid palette(mid); border-radius:6px;"
            " margin-top:12px; padding-top:8px; font-weight:600;}"
            "QGroupBox::title{subcontrol-origin:margin; left:10px; padding:0 4px; font-size:14pt;}"
            "QComboBox, QSpinBox, QLineEdit{min-height:34px;}"
            "QPushButton{min-height:34px; padding:0 10px;}"
            "QComboBox QAbstractItemView{font-size:16pt;}"
        )
        self._build_toolbar()
        self.show_display()

    @staticmethod
    def _wrap_scroll(widget: QWidget) -> QScrollArea:
        """把一块内容包成可滚动区域：16pt 字号在 720p 逻辑屏上也挤不坏。"""
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.NoFrame)
        area.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        area.setStyleSheet("QScrollArea{background:transparent;}")
        area.setWidget(widget)
        return area

    def _build_param_page(self, cfg: dict) -> QWidget:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        self.box_header = self._build_header()
        self.box_vars = self._build_vars()
        self.box_params = self._build_params()

        device_row = QHBoxLayout()
        device_row.setSpacing(12)
        self.panels: list[DevicePanel] = []
        for i, dcfg in enumerate(cfg["devices"]):
            panel = DevicePanel(i, dcfg)
            self.panels.append(panel)
            device_row.addWidget(panel, 1)
        holder = QWidget()
        holder.setLayout(device_row)

        log_frame = QFrame()
        log_frame.setObjectName("logFrame")
        log_frame.setStyleSheet(
            "#logFrame{border:1px solid palette(mid); border-radius:6px;}"
        )
        log_layout = QVBoxLayout(log_frame)
        log_layout.setContentsMargins(8, 5, 8, 8)
        log_layout.setSpacing(4)

        log_title = QLabel("日志")
        log_title.setStyleSheet("font-weight:600; padding-left:2px;")
        log_layout.addWidget(log_title)

        self.logview = QPlainTextEdit()
        self.logview.setReadOnly(True)
        self.logview.setMaximumBlockCount(3000)
        self.logview.setStyleSheet("QPlainTextEdit{border:none;}")
        log_layout.addWidget(self.logview, 1)

        splitter = QSplitter(Qt.Vertical)
        splitter.setObjectName("mainSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(7)
        splitter.setStyleSheet(
            "QSplitter::handle:vertical{background: palette(midlight);"
            " border-radius:3px; margin:1px 4px;}"
        )
        for widget, min_h in ((self._wrap_scroll(self.box_header), 64),
                              (self._wrap_scroll(self.box_vars), 60),
                              (self._wrap_scroll(self.box_params), 60),
                              (self._wrap_scroll(holder), 140),
                              (log_frame, 80)):
            widget.setMinimumHeight(min_h)
            splitter.addWidget(widget)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 0)
        splitter.setStretchFactor(2, 0)
        splitter.setStretchFactor(3, 3)
        splitter.setStretchFactor(4, 2)
        splitter.setSizes([150, 90, 90, 330, 190])
        self.splitter = splitter
        root.addWidget(splitter, 1)
        return central

    def show_display(self) -> None:
        self.stack.setCurrentWidget(self.display_host)
        self.act_view.setText("参数界面")
        self.act_view.setToolTip("切换到参数设置界面")

    def show_params(self) -> None:
        self.stack.setCurrentWidget(self.page_param)
        self.act_view.setText("展示界面")
        self.act_view.setToolTip("切换到只看数值的展示界面")
        QTimer.singleShot(0, self._init_splitter_sizes)

    def _toggle_view(self) -> None:
        if self.stack.currentWidget() is self.display_host:
            self.show_params()
        else:
            self.show_display()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._split_ready:
            # 首次显示后再分配，否则 Qt 会按最小高度重新折算
            self._split_ready = True
            QTimer.singleShot(0, self._init_splitter_sizes)

    def _init_splitter_sizes(self) -> None:
        """按分割区的真实可用高度分配：PLC/变量/参数给固定值，其余留给设备面板，日志留一条。

        必须让四段之和等于可用高度，否则 Qt 会按比例压缩，设备面板会被挤到最小。
        """
        total = self.splitter.height() or max(420, self.height() - 90)
        head, vars_h, params_h = 150, 96, 96
        if total < 640:
            log_h = max(80, int(total * 0.17))
        else:
            log_h = max(150, int(total * 0.26))
        dev_h = max(140, total - head - vars_h - params_h - log_h)
        self.splitter.setSizes([head, vars_h, params_h, dev_h, log_h])

    def _build_header(self) -> QWidget:
        box = QGroupBox("PLC 连接")
        plc_cfg = self.cfg["plc"]
        outer = QVBoxLayout()
        outer.setSpacing(8)

        self.edit_plc_host = QLineEdit(str(plc_cfg.get("host", "192.168.2.1")))
        self.edit_plc_host.setFixedWidth(230)
        self.edit_plc_host.setPlaceholderText("例如 192.168.2.1")

        self.spin_plc_port = QSpinBox()
        self.spin_plc_port.setRange(1, 65535)
        self.spin_plc_port.setValue(int(plc_cfg.get("port", 502)))
        self.spin_plc_port.setFixedWidth(130)

        self.spin_plc_unit = QSpinBox()
        self.spin_plc_unit.setRange(0, 255)
        self.spin_plc_unit.setValue(int(plc_cfg.get("unit_id", 1)))
        self.spin_plc_unit.setFixedWidth(100)

        self.lbl_conn = QLabel("未连接")
        self.lbl_conn.setStyleSheet("font-weight:500;")
        self.lbl_hb = QLabel("心跳：-")
        self.lbl_joint = QLabel("接头信号：-")
        self.lbl_print = QLabel("打印信号：-")
        self.lbl_reset = QLabel("复位请求：-")

        self.btn_counter = QPushButton("计数器校正…")
        self.btn_counter.clicked.connect(self._open_counter_dialog)

        row1 = QHBoxLayout()
        row1.setSpacing(0)
        spread_row(row1, [
            [QLabel("IP 地址"), self.edit_plc_host],
            [QLabel("端口"), self.spin_plc_port],
            [QLabel("从站号"), self.spin_plc_unit],
            [QLabel("状态"), self.lbl_conn],
        ])

        row2 = QHBoxLayout()
        row2.setSpacing(0)
        spread_row(row2, [
            [self.lbl_hb],
            [self.lbl_joint],
            [self.lbl_print],
            [self.lbl_reset],
            [self.btn_counter],
        ])

        outer.addLayout(row1)
        outer.addLayout(row2)
        box.setLayout(outer)
        return box

    def _build_vars(self) -> QWidget:
        box = QGroupBox("打印变量")
        row = QHBoxLayout()

        self.pad_width = int(self.cfg["variables"].get("pad_width", 4))
        self._syncing = False

        self.edit_s1 = QLineEdit(R.format_var(int(self.cfg["variables"]["s1"]), self.pad_width))
        self.edit_s2 = QLineEdit(R.format_var(int(self.cfg["variables"]["s2"]), self.pad_width))
        validator = QIntValidator(0, 2_000_000_000, self)
        for edit in (self.edit_s1, self.edit_s2):
            edit.setValidator(validator)
            edit.setFixedWidth(240)
            # 边输入边生效：不用点“应用”，下一件就打这个值
            edit.textChanged.connect(self._on_var_edited)
            edit.editingFinished.connect(self._on_var_edited)

        btn_apply = QPushButton("应用")
        btn_apply.clicked.connect(self._apply_vars)
        btn_send = QPushButton("立即下发")
        btn_send.setToolTip("把当前 S1/S2 立刻发给激光机（不发打印指令）")
        btn_send.clicked.connect(self._send_now)

        row.setSpacing(0)
        spread_row(row, [
            [QLabel("S1 棒号"), self.edit_s1],
            [QLabel("S2 流水号"), self.edit_s2],
            [btn_apply, btn_send],
        ])

        box.setLayout(row)
        return box

    def _build_params(self) -> QWidget:
        box = QGroupBox("产品参数")
        row = QHBoxLayout()

        pcfg = self.cfg.get("params", {})
        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(0, 1_000_000)
        self.spin_interval.setValue(int(pcfg.get("interval_pulses", 0)))
        self.spin_interval.setFixedWidth(200)

        self.spin_compensation = QSpinBox()
        self.spin_compensation.setRange(0, 1_000_000)
        self.spin_compensation.setValue(int(pcfg.get("compensation_pulses", 0)))
        self.spin_compensation.setFixedWidth(200)

        btn_write = QPushButton("写入 PLC")
        btn_write.clicked.connect(self._write_params)

        row.setSpacing(0)
        spread_row(row, [
            [QLabel("棒号补偿脉冲"), self.spin_compensation],   # 通过它给每次来一个棒号后补偿一定脉冲才输出
            [QLabel("打码间隔脉冲"), self.spin_interval],       # 通过它来控制每次打码间隔多少脉冲
            [btn_write],
        ])

        box.setLayout(row)
        return box

    def _build_toolbar(self) -> None:
        bar = self.addToolBar("主工具栏")
        bar.setMovable(False)

        self.act_view = QPushButton("参数界面")
        self.act_view.setToolTip("切换到参数设置界面")
        self.act_view.clicked.connect(self._toggle_view)

        self.act_run = QPushButton("停止运行")
        self.act_run.setToolTip("停止运行时不再向激光机下发变量；再点一次恢复")
        self.act_run.clicked.connect(self._toggle_sending)
        self.act_save = QPushButton("保存配置并重连")
        self.act_save.clicked.connect(self._save_and_reconnect)

        bar.addWidget(self.act_view)
        bar.addSeparator()
        bar.addWidget(self.act_run)
        bar.addSeparator()
        bar.addWidget(self.act_save)

        spacer = QWidget()
        spacer.setSizePolicy(spacer.sizePolicy().horizontalPolicy(), spacer.sizePolicy().verticalPolicy())
        bar.addWidget(spacer)

    # ---------------------------------------------------------------- 事件
    def _wire_bus(self) -> None:
        self.bus.log.connect(self._append_log)
        self.bus.device_state.connect(self._on_device_state)
        self.bus.device_diag.connect(self._on_device_diag)
        self.bus.plc_state.connect(self._on_plc_state)
        self.bus.machine_state.connect(self._on_machine_state)

    def _parse_var(self, widget: QLineEdit) -> int | None:
        text = widget.text().strip()
        if not text:
            return None
        try:
            return int(text)
        except ValueError:
            return None

    def _on_var_edited(self) -> None:
        """输入框内容变化立刻写入共享状态，保证下一件打印用的是当前值。"""
        if self._syncing or not hasattr(self, "store"):
            return
        s1 = self._parse_var(self.edit_s1)
        s2 = self._parse_var(self.edit_s2)
        kwargs = {}
        if s1 is not None:
            kwargs["s1"] = s1
        if s2 is not None:
            kwargs["s2"] = s2
        if kwargs:
            self.store.update(**kwargs)

    def _append_log(self, level: str, text: str) -> None:
        self.logview.appendPlainText(f"{text}")
        if hasattr(self, "page_display"):
            self.page_display.push_log(level, text)

    def _on_device_state(self, index: int, state: str, detail: str) -> None:
        if 0 <= index < len(self.panels):
            self.panels[index].set_state(state, detail)
        if 0 <= index < len(self.devices):
            self.page_display.set_device(index, self.devices[index].enabled, state)

    def _on_device_diag(self, index: int, text: str) -> None:
        if 0 <= index < len(self.panels):
            self.panels[index].set_diag(text)

    def _on_plc_state(self, snapshot) -> None:
        if snapshot.plc_online:
            self.lbl_conn.setText("已连接")
            self.lbl_conn.setStyleSheet("color:#1e8e3e; font-weight:500;")
        else:
            self.lbl_conn.setText("未连接")
            self.lbl_conn.setStyleSheet("color:#d93025; font-weight:500;")

        self.lbl_hb.setText(f"心跳：{snapshot.plc_heartbeat} {'正常' if snapshot.plc_heartbeat_ok else '停滞'}")
        self.lbl_joint.setText(f"接头信号：{snapshot.joint_seq}")
        self.lbl_print.setText(f"打印信号：{snapshot.print_seq}")
        self.lbl_reset.setText(f"复位请求：{snapshot.reset_req}")
        self.page_display.set_plc(snapshot)

    def _on_machine_state(self, snapshot) -> None:
        self._last_state = snapshot
        self._sync_edits(snapshot)
        self.page_display.set_vars(snapshot, self.pad_width)

    def _sync_edits(self, snapshot) -> None:
        """把状态里的值回填到输入框（补零），期间屏蔽信号避免回环。"""
        self._syncing = True
        try:
            text1 = R.format_var(snapshot.s1, self.pad_width)
            text2 = R.format_var(snapshot.s2, self.pad_width)
            if self.edit_s1.text() != text1:
                self.edit_s1.setText(text1)
            if self.edit_s2.text() != text2:
                self.edit_s2.setText(text2)
        finally:
            self._syncing = False

    def _refresh(self) -> None:
        """保留给定时器调用（目前无需周期刷新，状态由信号驱动）。"""

    # ---------------------------------------------------------------- 动作
    def _apply_vars(self) -> None:
        s1 = self._parse_var(self.edit_s1)
        s2 = self._parse_var(self.edit_s2)
        if s1 is None or s2 is None:
            self.log.warning("S1 / S2 必须是非负整数，请检查输入")
            return
        self.store.update(s1=s1, s2=s2)
        snap = self.store.snapshot()
        self._sync_edits(snap)
        self.log.info(
            "变量已设定：S1=%s S2=%s（下一件生效）",
            R.format_var(s1, self.pad_width), R.format_var(s2, self.pad_width),
        )

    def _toggle_sending(self) -> None:
        st = self.store.snapshot()
        new_sending = not st.sending
        self.store.update(sending=new_sending)
        self.act_run.setText("停止运行" if new_sending else "开启运行")
        self.log.info("软件%s运行", "恢复" if new_sending else "已停止")
        if new_sending:
            # 恢复时立刻把当前值补发一次，避免激光机里还是暂停前的旧码
            snap = self.store.snapshot()
            for dev in self.devices:
                if dev.enabled and dev.state == DeviceState.READY:
                    dev.submit(
                        make_setvars_job(snap.s1, snap.s2, self.pad_width, "恢复运行"), ttl=5.0
                    )

    def _plc_cfg_from_ui(self) -> dict:
        """把界面上填的 IP / 端口 / 从站号合并进 PLC 配置。"""
        cfg = dict(self.cfg["plc"])
        host = self.edit_plc_host.text().strip()
        if host:
            cfg["host"] = host
        cfg["port"] = int(self.spin_plc_port.value())
        cfg["unit_id"] = int(self.spin_plc_unit.value())
        return cfg

    def _restart_plc(self) -> None:
        """用界面上的地址重建 PLC 链路（启动即自动连接，无手动断开入口）。"""
        host = self.edit_plc_host.text().strip()
        if not host:
            self.log.warning("PLC IP 地址不能为空，请先填写")
            self.edit_plc_host.setFocus()
            return
        self.cfg["plc"] = self._plc_cfg_from_ui()
        if self.plc is not None and self.plc.is_alive():
            self.plc.stop()
            self.plc.join(timeout=2.0)
        self.plc = PlcLink(self.cfg["plc"], self.bus, self.store, self.log)
        self.plc.wake_event = self.wake_event
        self.plc.set_params(
            int(self.cfg.get("params", {}).get("interval_pulses", 0)),
            int(self.cfg.get("params", {}).get("compensation_pulses", 0)),
        )
        self.plc.start()
        self.log.info(
            "正在连接 PLC %s:%s（从站号 %s）...",
            self.cfg["plc"]["host"], self.cfg["plc"]["port"], self.cfg["plc"]["unit_id"],
        )

    def _save_and_reconnect(self) -> None:
        for i, panel in enumerate(self.panels):
            self.cfg["devices"][i] = panel.read_cfg()
        s1 = self._parse_var(self.edit_s1)
        s2 = self._parse_var(self.edit_s2)
        if s1 is not None:
            self.cfg["variables"]["s1"] = s1
        if s2 is not None:
            self.cfg["variables"]["s2"] = s2
        self.cfg["variables"]["pad_width"] = self.pad_width
        self.cfg["params"] = {
            "interval_pulses": self.spin_interval.value(),
            "compensation_pulses": self.spin_compensation.value(),
        }
        self.cfg["plc"] = self._plc_cfg_from_ui()
        save_config(self.cfg)
        # 保存配置也要让当前运行状态跟上，否则会出现“文件改了但下次还发旧值”
        if s1 is not None or s2 is not None:
            self.store.update(**{k: v for k, v in (("s1", s1), ("s2", s2)) if v is not None})
        self.log.info("配置已保存，正在重连 PLC 与设备链路")
        self._restart_plc()
        for panel, dev in zip(self.panels, self.devices):
            dev.reconfigure(panel.read_cfg())

    def _send_now(self) -> None:
        """手动把当前变量发给激光机（不发打印指令，激光机仍由硬件触发）。"""
        s1 = self._parse_var(self.edit_s1)
        s2 = self._parse_var(self.edit_s2)
        if s1 is None or s2 is None:
            self.log.warning("S1 / S2 必须是非负整数，请检查输入")
            return
        self.store.update(s1=s1, s2=s2)
        active = [d for d in self.devices if d.enabled and d.state == DeviceState.READY]
        if not active:
            self.log.warning("没有就绪的设备，无法下发")
            return
        self.log.info(
            "手动下发 S1=%s S2=%s",
            R.format_var(s1, self.pad_width), R.format_var(s2, self.pad_width),
        )
        for dev in active:
            dev.submit(make_setvars_job(s1, s2, self.pad_width, "手动"), ttl=5.0)

    def _write_params(self) -> None:
        if self.plc is None or not self.plc.client.connected:
            self.log.warning("PLC 未连接，产品参数未写入")
            QMessageBox.warning(self, "无法写入", "PLC 未连接")
            return

        interval = self.spin_interval.value()
        compensation = self.spin_compensation.value()
        ok, msg = self.plc.write_params(interval, compensation)
        if not ok:
            self.log.error("产品参数写入失败：%s", msg)
            QMessageBox.warning(self, "写入失败", msg)
            return

        self.cfg.setdefault("params", {})
        self.cfg["params"]["interval_pulses"] = interval
        self.cfg["params"]["compensation_pulses"] = compensation
        save_config(self.cfg)
        self.page_display.set_params(interval, compensation)
        self.log.info("棒号补偿 / 打码间隔已写入并保存：%s", msg)

    def _open_counter_dialog(self) -> None:
        if self.plc is None or not self.plc.client.connected:
            self.log.warning("PLC 未连接，无法校正计数器")
            QMessageBox.warning(self, "无法写入", "PLC 未连接")
            return

        snap = self.store.snapshot()
        dlg = CounterDialog(snap.joint_seq, snap.print_seq, self)
        if dlg.exec() != QDialog.Accepted:
            return

        joint, print_seq, reset_vars = dlg.values()
        ok, msg, actual = self.plc.write_counters(joint, print_seq)
        if not ok:
            self.log.error("计数器写入失败：%s", msg)
            QMessageBox.warning(self, "写入失败", msg)
            return

        self.log.info("计数器校正成功：%s", msg)
        # 用回读到的真实值做新基线，避免下一轮被误判成计数器回退
        if actual is not None:
            self.coord.resync_counters(*actual)

        if reset_vars:
            self.store.update(s1=1, s2=1)
            self._sync_edits(self.store.snapshot())
            for dev in self.devices:
                if dev.enabled and dev.state == DeviceState.READY:
                    dev.submit(make_setvars_job(1, 1, self.pad_width, "计数器校正归零"), ttl=5.0)
            self.log.info("S1 / S2 已重置为 0001")

        timer = self._apply_timers.get(index)
        if timer is not None:
            timer.start(700)

    def _apply_device_cfg(self, index: int) -> None:
        """设备参数改动后立即生效并落盘，不用再点“保存配置并重连”。"""
        if not (0 <= index < len(self.devices)):
            return
        cfg = self.panels[index].read_cfg()
        self.cfg["devices"][index] = cfg
        save_config(self.cfg)
        self.devices[index].reconfigure(cfg)
        self.log.info(
            "设备%d 参数已生效：端口 %s @ %s %s",
            index + 1, cfg["port"], cfg["baudrate"], cfg.get("framing", "8N1"),
        )


    # ---------------------------------------------------------------- 退出
    def closeEvent(self, event) -> None:  # noqa: N802
        self.log.info("正在退出 ...")
        self.timer.stop()
        self.coord.stop()
        if self.plc:
            self.plc.stop()
        for dev in self.devices:
            dev.shutdown()
        super().closeEvent(event)
