"""串口诊断：判断“串口打开了但激光机没应答”到底是哪一环。

现场最常见的四种情况，这个工具能直接分辨：
  1. 串口不存在 / 被别的程序占用     → 打不开
  2. 波特率和激光机不一致            → 收到乱码或完全没回应
  3. TX/RX 没交叉、或用了 TTL 电平    → 完全没回应
  4. 激光机不在 Remote /串口未激活    → 收到 NAK 或命令被拒
"""

from __future__ import annotations

import time

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from .. import protocol
from ..transport import parse_framing

BAUD_LIST = [9600, 19200, 38400, 57600, 115200]
FRAMING_LIST = ["8N1", "7E1", "8E1", "7O1"]


def list_serial_ports() -> list[tuple[str, str]]:
    """返回 [(设备名, 描述)]，例如 [("COM3", "USB-SERIAL CH340 (COM3)")]。"""
    try:
        from serial.tools import list_ports
    except Exception:  # noqa: BLE001
        return []
    out = []
    for p in list_ports.comports():
        out.append((p.device, p.description or ""))
    return sorted(out)


def populate_port_combo(combo, current: str) -> None:
    """把系统里检测到的串口填进可编辑下拉框，保留已配置但当前没检测到的端口。"""
    current = (current or "").strip()
    ports = list_serial_ports()
    combo.blockSignals(True)
    try:
        combo.clear()
        found = False
        for device, desc in ports:
            combo.addItem(f"{device}  {desc}".strip(), device)
            if device.upper() == current.upper():
                found = True
        if current and not found:
            combo.addItem(f"{current}  （系统中未检测到）", current)
        elif not ports:
            combo.addItem("（没有检测到串口，可手动输入）", "")
        combo.setEditText(current)
    finally:
        combo.blockSignals(False)


def combo_port(combo) -> str:
    """从（可编辑）下拉框取端口：选中项取数据，手输取第一段并统一大写。"""
    data = combo.currentData()
    if data and combo.currentText().strip() == combo.itemText(combo.currentIndex()):
        return str(data).strip()
    text = combo.currentText().strip()
    if not text or text.startswith("（"):
        return ""
    head = text.split()[0]
    return head.upper() if head.upper().startswith("COM") else head


def probe_port(port: str, baudrate: int, timeout: float = 0.8,
               framing: str = "8N1") -> tuple[bool, str]:
    """打开串口，发 GetVersion，判断对面是不是激光机。"""
    import serial

    bytesize, parity, stopbits = parse_framing(framing)
    try:
        ser = serial.Serial(
            port=port,
            baudrate=baudrate,
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            timeout=0.1,
            write_timeout=0.5,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"打不开：{exc}"

    try:
        ser.reset_input_buffer()
        ser.write(protocol.encode("GetVersion"))
        ser.flush()
        deadline = time.monotonic() + timeout
        buf = b""
        while time.monotonic() < deadline:
            chunk = ser.read(64)
            if chunk:
                buf += chunk
            if b"\r\n" in buf:
                break
        if not buf:
            return False, "无应答（超时）——波特率不对 / TX-RX 未交叉 / 激光机未上电或不在远程"
        line = buf.split(b"\r\n")[0]
        try:
            res = protocol.parse(line)
        except protocol.ProtocolError:
            return False, f"收到 {len(buf)} 字节但不是协议帧 {buf[:24]!r}（波特率或线序不对）"
        if res.ok:
            return True, f"应答 ACK {res.code} {' '.join(res.args)}".strip()
        return False, f"应答 NAK {res.code}（协议能通，但命令被拒绝：检查激光机是否 Remote）"
    finally:
        try:
            ser.close()
        except Exception:  # noqa: BLE001
            pass


class SerialScanDialog(QDialog):
    def __init__(self, port_hint: str = "", baud_hint: int = 19200, parent=None,
                 framing_hint: str = "8N1") -> None:
        super().__init__(parent)
        self.setWindowTitle("串口诊断")
        self.setModal(True)
        self.resize(640, 420)

        self.combo_port = QComboBox()
        self.combo_port.setMinimumWidth(320)
        self._reload_ports(port_hint)

        self.combo_baud = QComboBox()
        self.combo_baud.setEditable(True)
        self.combo_baud.addItems([str(b) for b in BAUD_LIST])
        self.combo_baud.setCurrentText(str(baud_hint))

        self.combo_framing = QComboBox()
        self.combo_framing.addItems(FRAMING_LIST)
        self.combo_framing.setCurrentText(str(framing_hint or "8N1"))

        btn_refresh = QPushButton("刷新")
        btn_refresh.clicked.connect(lambda: self._reload_ports(self.combo_port.currentData() or ""))

        btn_test = QPushButton("测试该端口")
        btn_test.clicked.connect(self._test_one)
        btn_scan = QPushButton("扫描全部组合")
        btn_scan.clicked.connect(self._scan_bauds)

        row_port = QHBoxLayout()
        row_port.addWidget(self.combo_port, 1)
        row_port.addWidget(btn_refresh)

        form = QFormLayout()
        form.addRow("串口", row_port)
        form.addRow("波特率", self.combo_baud)
        form.addRow("帧格式", self.combo_framing)

        row_btn = QHBoxLayout()
        row_btn.addWidget(btn_test)
        row_btn.addWidget(btn_scan)
        row_btn.addStretch(1)

        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setFont(self.font())
        self.output.setPlaceholderText("点上面的按钮开始检测。旁边那台设备会被暂时停掉，检测完自动恢复。")

        hint = QLabel("说明：检测会占用串口，期间该设备暂停；每次测试约 1 秒。")
        hint.setStyleSheet("color: palette(mid); font-size: 11px;")
        hint.setWordWrap(True)

        buttons = QDialogButtonBox(QDialogButtonBox.Close)
        buttons.button(QDialogButtonBox.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addLayout(row_btn)
        layout.addWidget(self.output, 1)
        layout.addWidget(hint)
        layout.addWidget(buttons)

    # ------------------------------------------------------------ 内部
    def _reload_ports(self, keep: str) -> None:
        self.combo_port.clear()
        ports = list_serial_ports()
        for device, desc in ports:
            label = f"{device}  {desc}".strip()
            self.combo_port.addItem(label, device)
        if not ports:
            self.combo_port.addItem("（没有检测到串口）", "")
        for i in range(self.combo_port.count()):
            if self.combo_port.itemData(i) == keep:
                self.combo_port.setCurrentIndex(i)
                break

    def _append(self, text: str) -> None:
        self.output.appendPlainText(f"{time.strftime('%H:%M:%S')}  {text}")
        self.output.verticalScrollBar().setValue(self.output.verticalScrollBar().maximum())
        _process_events()

    def _test_one(self) -> None:
        port = self.combo_port.currentData() or ""
        if not port:
            self._append("没有选中串口")
            return
        try:
            baud = int(self.combo_baud.currentText())
        except ValueError:
            self._append(f"波特率不是数字：{self.combo_baud.currentText()}")
            return
        framing = self.combo_framing.currentText()
        ok, msg = probe_port(port, baud, framing=framing)
        self._append(f"{'✔' if ok else '✘'} {port} @ {baud} {framing}：{msg}")

    def _scan_bauds(self) -> None:
        port = self.combo_port.currentData() or ""
        if not port:
            self._append("没有选中串口")
            return

        # 先扫常见组合，命中就停，避免无谓等待
        combos = [(f, b) for f in ("8N1", "7E1") for b in BAUD_LIST]
        combos += [("8E1", b) for b in (9600, 19200)] + [("7O1", b) for b in (9600, 19200)]

        self._append(f"开始扫描 {port}（{len(combos)} 个 波特率×帧格式 组合）...")
        hit = None
        for framing, baud in combos:
            ok, msg = probe_port(port, baud, timeout=0.6, framing=framing)
            self._append(f"  {'✔' if ok else '✘'} {baud} {framing}：{msg}")
            if ok:
                hit = (baud, framing)
                break

        if hit:
            self._append(f"结论：可用 【{hit[0]} 波特率 + {hit[1]} 帧格式】")
            self._append(f"      请在设备面板把波特率改成 {hit[0]}、帧格式改成 {hit[1]}（改完自动生效）")
        else:
            self._append("结论：全部无应答 —— 优先查线（TX/RX 交叉、是否 RS232 电平）、")
            self._append("      激光机是否上电/处于 Remote、串口功能是否启用（Setup.txt 里 active 1）")


def _process_events() -> None:
    """让界面在同步检测期间能刷新（检测本身很短）。"""
    try:
        from PySide6.QtWidgets import QApplication

        QApplication.processEvents()
    except Exception:  # noqa: BLE001
        pass
