"""主界面（PySide6）。"""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QFont, QIcon, QIntValidator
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
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import registers as R
from ..config import resource_path, save_config
from ..coordinator import PrintCoordinator
from ..device import DeviceState, LaserDevice
from ..jobs import make_probe_job, make_setvars_job
from ..plc_link import PlcLink
from .serial_scan import SerialScanDialog, combo_port, populate_port_combo

APP_VERSION = "v3.0"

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
        self.setTitle(f"{name}  ·  {'VJ7320' if self.legacy else 'VJ7739'}")


        self.enable = QCheckBox("启用本设备")
        self.enable.setChecked(bool(cfg.get("enabled", True)))

        self.transport = QComboBox()
        self.transport.addItems(["serial", "socket"])
        self.transport.setCurrentText(cfg.get("transport", "serial"))

        self.port = QComboBox()
        self.port.setEditable(True)
        self.port.setMinimumWidth(240)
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

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight)
        form.addRow("启用", self.enable)
        form.addRow("链路", self.transport)
        form.addRow("端口", port_row)
        form.addRow("波特率", self.baud)

        self.framing = QComboBox()
        self.framing.addItems(["8N1", "7E1", "8E1", "7O1"])
        self.framing.setCurrentText(str(cfg.get("framing", "8N1")))
        self.framing.setToolTip("数据位/校验/停止位。Videojet 有些出厂是 7E1，默认 8N1")
        if self.legacy:
            self.framing.setCurrentText("8N1")
            self.framing.setEnabled(False)
            self.framing.setToolTip("7320 老机型按现场配置固定 19200-8N1，不可改")
        form.addRow("帧格式", self.framing)

        self.lamp = QLabel("●")
        self.lamp.setFont(QFont("Segoe UI", 16))
        self.lamp.setStyleSheet(f"color:{STATE_COLOR[DeviceState.OFFLINE]};")
        self.state_text = QLabel(DeviceState.OFFLINE)
        self.state_text.setStyleSheet("font-weight:500;")
        self.detail = QLabel("")
        self.detail.setWordWrap(True)
        self.detail.setStyleSheet("color: palette(mid); font-size: 11px;")
        self.counter = QLabel("打标次数：-")
        self.counter.setStyleSheet("font-size: 11px;")

        lamp_row = QHBoxLayout()
        lamp_row.addWidget(self.lamp)
        lamp_row.addWidget(self.state_text, 1)

        self.btn_probe = QPushButton("变量自检")
        self.btn_probe.setToolTip("发送 GetVarNames 检查模板里是否存在 S1、S2")
        self.btn_scan = QPushButton("串口诊断…")
        self.btn_scan.setToolTip("逐个波特率探测，判断串口对面到底是不是激光机")
        self.diag = QLabel("连续失败 0 次")
        self.diag.setStyleSheet("color: palette(mid); font-size: 11px;")
        btn_row = QHBoxLayout()
        btn_row.addWidget(self.btn_probe)
        btn_row.addWidget(self.btn_scan)

        layout = QVBoxLayout()
        layout.addLayout(form)
        layout.addLayout(lamp_row)
        layout.addWidget(self.detail)
        layout.addWidget(self.counter)
        layout.addWidget(self.diag)
        layout.addLayout(btn_row)
        self.setLayout(layout)

    def set_state(self, state: str, detail: str) -> None:
        self.lamp.setStyleSheet(f"color:{STATE_COLOR.get(state, '#9aa0a6')};")
        self.state_text.setText(state)
        self.detail.setText(detail or "")

    def set_diag(self, text: str) -> None:
        self.diag.setText(text)

    def set_counter(self, value: int | None) -> None:
        self.counter.setText(f"打标次数：{value if value is not None else '-'}")

    def read_cfg(self) -> dict:
        return {
            "name": self.title(),
            "enabled": self.enable.isChecked(),
            "transport": self.transport.currentText(),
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
        self.resize(1120, 760)
        self._last_state = None
        self._start_ts = time.monotonic()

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
            LaserDevice(i, d["name"], d, bus, logger) for i, d in enumerate(cfg["devices"])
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

        self._apply_timers: dict[int, QTimer] = {}
        for index, (panel, dev) in enumerate(zip(self.panels, self.devices)):
            panel.btn_probe.clicked.connect(lambda _=False, d=dev: self._probe(d))
            panel.btn_scan.clicked.connect(lambda _=False, d=dev: self._serial_scan(d))
            # 改端口/波特率/帧格式/链路后自动重连（省得忘了点“保存配置并重连”）
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda i=index: self._apply_device_cfg(i))
            self._apply_timers[index] = timer
            panel.transport.currentTextChanged.connect(lambda _=None, i=index: self._schedule_apply(i))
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

    def _refresh_enable_mask(self) -> None:
        """把两台激光机的启用状态合成一个值回写给 PLC（VW1038）：0/1/2/3。"""
        mask = 0
        for index, panel in enumerate(self.panels):
            if panel.enable.isChecked():
                mask |= 1 << index
        self.store.update(enable_mask=mask)

    # ---------------------------------------------------------------- 界面
    def _build_ui(self, cfg: dict) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        root.addWidget(self._build_header())
        root.addWidget(self._build_vars())
        root.addWidget(self._build_params())

        device_row = QHBoxLayout()
        device_row.setSpacing(10)
        self.panels: list[DevicePanel] = []
        for i, dcfg in enumerate(cfg["devices"]):
            panel = DevicePanel(i, dcfg)
            self.panels.append(panel)
            device_row.addWidget(panel)
        holder = QWidget()
        holder.setLayout(device_row)
        root.addWidget(holder)

        log_frame = QFrame()
        log_frame.setObjectName("logFrame")
        log_frame.setStyleSheet(
            "#logFrame{border:1px solid palette(mid); border-radius:6px;}"
        )
        log_layout = QVBoxLayout(log_frame)
        log_layout.setContentsMargins(8, 5, 8, 8)
        log_layout.setSpacing(4)

        log_title = QLabel("日志")
        log_title.setStyleSheet("font-weight:500; padding-left:2px;")
        log_layout.addWidget(log_title)

        self.logview = QPlainTextEdit()
        self.logview.setReadOnly(True)
        self.logview.setMaximumBlockCount(3000)
        self.logview.setFont(QFont("Consolas", 9))
        self.logview.setStyleSheet("QPlainTextEdit{border:none;}")
        log_layout.addWidget(self.logview, 1)
        root.addWidget(log_frame, 1)

        self.setCentralWidget(central)
        self._build_toolbar()

    def _build_header(self) -> QWidget:
        box = QGroupBox("PLC 连接")
        plc_cfg = self.cfg["plc"]
        outer = QVBoxLayout()
        outer.setSpacing(8)

        self.edit_plc_host = QLineEdit(str(plc_cfg.get("host", "192.168.2.1")))
        self.edit_plc_host.setFixedWidth(150)
        self.edit_plc_host.setFont(QFont("Consolas", 10))
        self.edit_plc_host.setPlaceholderText("例如 192.168.2.1")

        self.spin_plc_port = QSpinBox()
        self.spin_plc_port.setRange(1, 65535)
        self.spin_plc_port.setValue(int(plc_cfg.get("port", 502)))
        self.spin_plc_port.setFixedWidth(90)

        self.spin_plc_unit = QSpinBox()
        self.spin_plc_unit.setRange(0, 255)
        self.spin_plc_unit.setValue(int(plc_cfg.get("unit_id", 1)))
        self.spin_plc_unit.setFixedWidth(70)

        self.lbl_conn = QLabel("未连接")
        self.lbl_conn.setStyleSheet("font-weight:500;")
        self.lbl_hb = QLabel("心跳：-")
        self.lbl_joint = QLabel("接头信号：-")
        self.lbl_print = QLabel("打印信号：-")
        self.lbl_reset = QLabel("复位请求：-")

        row1 = QHBoxLayout()
        row1.setSpacing(8)
        row1.addWidget(QLabel("IP 地址"))
        row1.addWidget(self.edit_plc_host)
        row1.addSpacing(10)
        row1.addWidget(QLabel("端口"))
        row1.addWidget(self.spin_plc_port)
        row1.addSpacing(10)
        row1.addWidget(QLabel("从站号"))
        row1.addWidget(self.spin_plc_unit)
        row1.addSpacing(18)
        row1.addWidget(QLabel("状态"))
        row1.addWidget(self.lbl_conn)
        row1.addStretch(1)

        row2 = QHBoxLayout()
        row2.setSpacing(18)
        for widget in (self.lbl_hb, self.lbl_joint, self.lbl_print, self.lbl_reset):
            row2.addWidget(widget)
        row2.addSpacing(12)
        self.btn_counter = QPushButton("计数器校正…")
        self.btn_counter.clicked.connect(self._open_counter_dialog)
        row2.addWidget(self.btn_counter)
        row2.addStretch(1)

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
            edit.setFixedWidth(160)
            edit.setFont(QFont("Consolas", 11))
            # 边输入边生效：不用点“应用”，下一件就打这个值
            edit.textChanged.connect(self._on_var_edited)
            edit.editingFinished.connect(self._on_var_edited)

        btn_apply = QPushButton("应用")
        btn_apply.clicked.connect(self._apply_vars)
        btn_send = QPushButton("立即下发")
        btn_send.setToolTip("把当前 S1/S2 立刻发给激光机（不发打印指令）")
        btn_send.clicked.connect(self._send_now)

        row.addWidget(QLabel("S1 棒号"))
        row.addWidget(self.edit_s1)
        row.addSpacing(18)
        row.addWidget(QLabel("S2 流水号"))
        row.addWidget(self.edit_s2)
        row.addSpacing(12)
        row.addWidget(btn_apply)
        row.addWidget(btn_send)
        row.addStretch(1)

        box.setLayout(row)
        return box

    def _build_params(self) -> QWidget:
        box = QGroupBox("产品参数")
        row = QHBoxLayout()

        pcfg = self.cfg.get("params", {})
        self.spin_interval = QSpinBox()
        self.spin_interval.setRange(0, 1_000_000)
        self.spin_interval.setValue(int(pcfg.get("interval_pulses", 0)))
        self.spin_interval.setFixedWidth(130)

        self.spin_compensation = QSpinBox()
        self.spin_compensation.setRange(0, 1_000_000)
        self.spin_compensation.setValue(int(pcfg.get("compensation_pulses", 0)))
        self.spin_compensation.setFixedWidth(130)

        btn_write = QPushButton("写入 PLC")
        btn_write.clicked.connect(self._write_params)

        row.addWidget(QLabel("棒号补偿脉冲"))  #通过它给每次来一个棒号后补偿一定脉冲才输出
        row.addWidget(self.spin_compensation)
        row.addSpacing(18)
        row.addWidget(QLabel("打码间隔脉冲"))  #通过它来控制每次打码间隔多少脉冲
        row.addWidget(self.spin_interval)
        row.addSpacing(12)
        row.addWidget(btn_write)
        row.addStretch(1)

        box.setLayout(row)
        return box

    def _build_toolbar(self) -> None:
        bar = self.addToolBar("主工具栏")
        bar.setMovable(False)

        self.act_run = QPushButton("停止运行")
        self.act_run.setToolTip("停止运行时不再向激光机下发变量；再点一次恢复")
        self.act_run.clicked.connect(self._toggle_sending)
        self.act_raw = QPushButton("报文监视")
        self.act_raw.setCheckable(True)
        self.act_raw.setToolTip("在日志区显示串口实际收发的十六进制报文（排障用）")
        self.act_raw.toggled.connect(self._toggle_raw)
        self.act_save = QPushButton("保存配置并重连")
        self.act_save.clicked.connect(self._save_and_reconnect)

        bar.addWidget(self.act_run)
        bar.addSeparator()
        bar.addWidget(self.act_raw)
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
        self.bus.device_raw.connect(self._on_device_raw)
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

    def _on_device_state(self, index: int, state: str, detail: str) -> None:
        if 0 <= index < len(self.panels):
            self.panels[index].set_state(state, detail)
            if 0 <= index < len(self.devices):
                self.panels[index].set_counter(self.devices[index].marking_counter)

    def _on_device_diag(self, index: int, text: str) -> None:
        if 0 <= index < len(self.panels):
            self.panels[index].set_diag(text)

    def _toggle_raw(self, checked: bool) -> None:
        for dev in self.devices:
            dev.debug_raw = checked
        self.log.info("报文监视%s", "已开启（日志区显示收发十六进制）" if checked else "已关闭")

    def _on_device_raw(self, index: int, text: str) -> None:
        self.logview.appendPlainText(text)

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

    def _on_machine_state(self, snapshot) -> None:
        self._last_state = snapshot
        self._sync_edits(snapshot)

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
        for panel, dev in zip(self.panels, self.devices):
            if dev.state in (DeviceState.OFFLINE, DeviceState.CONNECTING, DeviceState.ERROR):
                panel.set_counter(dev.marking_counter)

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

    def _probe(self, dev: LaserDevice) -> None:
        dev.submit(make_probe_job(), ttl=5.0)

    def _schedule_apply(self, index: int) -> None:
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

    def _serial_scan(self, dev: LaserDevice) -> None:
        """先释放该设备的串口，再做诊断，结束后自动恢复链路。"""
        port = str(dev.cfg.get("port", ""))
        baud = int(dev.cfg.get("baudrate", 19200))
        dev.shutdown()
        try:
            dlg = SerialScanDialog(port, baud, self, str(dev.cfg.get("framing", "8N1")))
            dlg.exec()
        finally:
            dev.start()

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
