"""串口下拉框的填充与取值（设备面板复用）。"""

from __future__ import annotations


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
