"""极简 Modbus TCP 客户端（只实现 FC03 / FC06 / FC16）。

不依赖 pymodbus，避免第三方版本差异，也保证现场离线可部署。
"""

from __future__ import annotations

import socket
import struct

PROTO_ID = 0


class ModbusError(Exception):
    """通讯或协议异常。"""


class ModbusTcpClient:
    def __init__(self, host: str, port: int = 502, unit_id: int = 1, timeout: float = 1.0) -> None:
        self.host = host
        self.port = int(port)
        self.unit_id = int(unit_id)
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None
        self._tid = 0

    # ---------------------------------------------------------------- 连接
    @property
    def connected(self) -> bool:
        return self._sock is not None

    def connect(self) -> None:
        self.close()
        try:
            sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
            sock.settimeout(self.timeout)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock = sock
        except Exception as exc:  # noqa: BLE001
            raise ModbusError(f"连接 {self.host}:{self.port} 失败：{exc}") from exc

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except Exception:  # noqa: BLE001
                pass
            self._sock = None

    # ---------------------------------------------------------------- 事务
    def _next_tid(self) -> int:
        self._tid = (self._tid + 1) & 0xFFFF
        return self._tid

    def _recv_exact(self, count: int) -> bytes:
        assert self._sock is not None
        buf = bytearray()
        while len(buf) < count:
            chunk = self._sock.recv(count - len(buf))
            if not chunk:
                raise ModbusError("连接被对端关闭")
            buf.extend(chunk)
        return bytes(buf)

    def _transact(self, pdu: bytes) -> bytes:
        if self._sock is None:
            raise ModbusError("未连接 PLC")
        tid = self._next_tid()
        header = struct.pack(">HHHB", tid, PROTO_ID, len(pdu) + 1, self.unit_id)
        try:
            self._sock.sendall(header + pdu)
            head = self._recv_exact(7)
            r_tid, r_proto, r_len, _unit = struct.unpack(">HHHB", head)
            body = self._recv_exact(max(0, r_len - 1))
        except ModbusError:
            self.close()
            raise
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise ModbusError(f"Modbus 收发失败：{exc}") from exc

        if r_tid != tid or r_proto != PROTO_ID:
            raise ModbusError(f"报文错位 (tid {r_tid} != {tid})")

        func = body[0]
        if func & 0x80:
            code = body[1] if len(body) > 1 else -1
            raise ModbusError(f"Modbus 异常码 {code}")
        return body

    # ---------------------------------------------------------------- 功能码
    def read_holding(self, address: int, count: int) -> list[int]:
        if not 1 <= count <= 125:
            raise ModbusError(f"读取数量非法: {count}")
        pdu = struct.pack(">BHH", 0x03, address, count)
        body = self._transact(pdu)
        if body[0] != 0x03:
            raise ModbusError(f"应答功能码不符: {body[0]:#x}")
        byte_count = body[1]
        data = body[2 : 2 + byte_count]
        if len(data) != byte_count:
            raise ModbusError("应答数据长度不足")
        return list(struct.unpack(">" + "H" * (byte_count // 2), data))

    def write_register(self, address: int, value: int) -> None:
        pdu = struct.pack(">BHH", 0x06, address, value & 0xFFFF)
        self._transact(pdu)

    def write_registers(self, address: int, values: list[int]) -> None:
        if not values:
            return
        payload = b"".join(struct.pack(">H", v & 0xFFFF) for v in values)
        pdu = struct.pack(">BHHB", 0x10, address, len(values), len(payload)) + payload
        self._transact(pdu)
