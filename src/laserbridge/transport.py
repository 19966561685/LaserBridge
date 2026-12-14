"""物理链路抽象：真实串口 / TCP 仿真口，两者对上层完全等价。

真实设备：transport = "serial"，port = "COM3"
仿真测试：transport = "socket"，port = "127.0.0.1:7101"
"""

from __future__ import annotations

import socket
import time


class TransportError(Exception):
    """链路打开/读写失败。"""


class Transport:
    """按 CRLF 分帧的字节流。"""

    name = "transport"

    def __init__(self) -> None:
        self._buf = bytearray()

    # -------------------------------------------------- 子类实现
    def open(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def write(self, data: bytes) -> None:
        raise NotImplementedError

    def _read_some(self, timeout: float) -> bytes:
        raise NotImplementedError

    # -------------------------------------------------- 通用逻辑
    def warning(self) -> str:
        """链路层面的额外提示（例如“这是蓝牙串口”），默认无。"""
        return ""

    def _emit_raw(self, direction: str, data: bytes) -> None:
        """报文监视：把实际收发的原始字节抛给上层（默认不启用）。"""
        fn = getattr(self, "raw_log", None)
        if fn is None:
            return
        try:
            fn(direction, bytes(data))
        except Exception:  # noqa: BLE001
            pass

    def reset_buffer(self) -> None:
        self._buf.clear()

    def read_frame(self, timeout: float) -> bytes:
        """读取一行（不含 CRLF）。超时抛 TimeoutError。"""
        deadline = time.monotonic() + timeout
        while True:
            idx = self._buf.find(b"\r\n")
            if idx >= 0:
                line = bytes(self._buf[:idx])
                del self._buf[: idx + 2]
                if not line:          # 跳过空行
                    continue
                return line
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("等待应答超时")
            chunk = self._read_some(min(remaining, 0.2))
            if chunk:
                self._emit_raw("RX", chunk)      # 收到的每个字节块（含乱码）都上报
                self._buf.extend(chunk)


class SerialTransport(Transport):
    def __init__(self, port: str, baudrate: int = 19200, timeout: float = 0.05,
                 bytesize: int = 8, parity: str = "N", stopbits: int = 1) -> None:
        super().__init__()
        self.port = port
        self.baudrate = baudrate
        self.timeout = timeout
        self.bytesize = bytesize
        self.parity = parity
        self.stopbits = stopbits
        self._ser = None
        self.name = f"串口 {port}@{baudrate}-{bytesize}{parity}{stopbits}"

    def warning(self) -> str:
        return port_warning(self.port)

    def open(self) -> None:
        import serial  # 延迟导入，避免仿真环境没有 pyserial 时报错

        try:
            self._ser = serial.Serial(
                port=self.port,
                baudrate=self.baudrate,
                bytesize=self.bytesize,
                parity=self.parity,
                stopbits=self.stopbits,
                timeout=self.timeout,
                write_timeout=1.0,
            )
        except Exception as exc:  # noqa: BLE001
            raise TransportError(f"打开 {self.port} 失败：{exc}") from exc
        self.reset_buffer()

    def close(self) -> None:
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:  # noqa: BLE001
                pass
            self._ser = None

    def write(self, data: bytes) -> None:
        if self._ser is None:
            raise TransportError("串口未打开")
        self._emit_raw("TX", data)
        try:
            self._ser.write(data)
            self._ser.flush()
        except Exception as exc:  # noqa: BLE001
            raise TransportError(f"串口写入失败：{exc}") from exc

    def _read_some(self, timeout: float) -> bytes:
        if self._ser is None:
            raise TransportError("串口未打开")
        try:
            self._ser.timeout = timeout
            return self._ser.read(self._ser.in_waiting or 1)
        except Exception as exc:  # noqa: BLE001
            raise TransportError(f"串口读取失败：{exc}") from exc


class SocketTransport(Transport):
    """给仿真器用的 TCP 客户端，帧格式与串口完全一致。"""

    def __init__(self, host: str, port: int, timeout: float = 0.05) -> None:
        super().__init__()
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self.name = f"TCP {host}:{port}"

    def open(self) -> None:
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=2.0)
            self._sock.settimeout(self.timeout)
            self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except Exception as exc:  # noqa: BLE001
            raise TransportError(f"连接 {self.host}:{self.port} 失败：{exc}") from exc
        self.reset_buffer()

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:  # noqa: BLE001
                pass
            self._sock = None

    def write(self, data: bytes) -> None:
        if self._sock is None:
            raise TransportError("连接未建立")
        self._emit_raw("TX", data)
        try:
            self._sock.sendall(data)
        except Exception as exc:  # noqa: BLE001
            raise TransportError(f"发送失败：{exc}") from exc

    def _read_some(self, timeout: float) -> bytes:
        if self._sock is None:
            raise TransportError("连接未建立")
        try:
            self._sock.settimeout(timeout)
            return self._sock.recv(4096)
        except TimeoutError:
            return b""
        except socket.timeout:
            return b""
        except Exception as exc:  # noqa: BLE001
            raise TransportError(f"接收失败：{exc}") from exc


def describe_port(port: str) -> str:
    """返回串口的系统描述（例如 “USB-SERIAL CH340 (COM6)”），取不到返回空串。"""
    try:
        from serial.tools import list_ports
    except Exception:  # noqa: BLE001
        return ""
    try:
        for item in list_ports.comports():
            if str(item.device).upper() == str(port).upper():
                return item.description or ""
    except Exception:  # noqa: BLE001
        return ""
    return ""


def port_warning(port: str) -> str:
    """识别“这个串口根本不是激光机”的常见情况，返回一句提示。"""
    if not port:
        return ""
    desc = describe_port(port)
    if not desc:
        return f"；系统里找不到 {port}（USB 线未插好 / 驱动没装 / 端口号写错）"
    upper = desc.upper()
    if "蓝牙" in desc or "BLUETOOTH" in upper or "BTHENUM" in upper:
        return f"；{port} 是蓝牙虚拟串口（{desc}），不是激光机，请换 USB 转串口的 COM 口"
    if "调制解调器" in desc or "MODEM" in upper:
        return f"；{port} 是调制解调器（{desc}），不是激光机"
    if "USB-SERIAL" in upper or "CH340" in upper or "CP210" in upper or "FT232" in upper:
        return f"；{port} 是 USB 转串口（{desc}），驱动正常，重点查波特率与线序"
    return ""


def parse_framing(text: str | None) -> tuple[int, str, int]:
    """把 "8N1" / "7E1" 解析成 (bytesize, parity, stopbits)。"""
    t = (text or "8N1").strip().upper().replace("-", "")
    try:
        bytesize = int(t[0])
        parity = t[1]
        stopbits = int(t[2])
    except (IndexError, ValueError):
        return 8, "N", 1
    if bytesize not in (5, 6, 7, 8) or parity not in ("N", "O", "E") or stopbits not in (1, 2):
        return 8, "N", 1
    return bytesize, parity, stopbits


def build_transport(cfg: dict) -> Transport:
    """按配置创建链路对象。"""
    kind = (cfg.get("transport") or "serial").lower()
    if kind == "socket":
        host, _, port = str(cfg.get("port", "127.0.0.1:7101")).partition(":")
        return SocketTransport(host or "127.0.0.1", int(port or 7101))
    bytesize, parity, stopbits = parse_framing(cfg.get("framing"))
    return SerialTransport(
        str(cfg.get("port", "COM1")),
        int(cfg.get("baudrate", 19200)),
        bytesize=bytesize,
        parity=parity,
        stopbits=stopbits,
    )
