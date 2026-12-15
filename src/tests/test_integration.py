"""链路与协议测试：真实链路代码 + 两个仿真器，不使用任何硬件。

运行：python -m unittest tests.test_integration -v
"""

from __future__ import annotations

import logging
import pathlib
import socketserver
import sys
import threading
import time
import types
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from laserbridge import registers as R  # noqa: E402
from laserbridge.device import DeviceState, LaserDevice  # noqa: E402
from laserbridge.jobs import make_probe_job, make_setvars_job  # noqa: E402
from laserbridge.modbus import ModbusTcpClient  # noqa: E402
from tools import laser_sim, plc_sim  # noqa: E402

LASER_PORT = 17101
PLC_PORT = 15021


def dummy_bus():
    return types.SimpleNamespace(
        device_state=types.SimpleNamespace(emit=lambda *a, **k: None),
        log=types.SimpleNamespace(emit=lambda *a, **k: None),
        machine_state=types.SimpleNamespace(emit=lambda *a, **k: None),
        plc_state=types.SimpleNamespace(emit=lambda *a, **k: None),
        device_diag=types.SimpleNamespace(emit=lambda *a, **k: None),
    )


class TestLaserDevice(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.state = laser_sim.serve_in_thread(LASER_PORT)
        cls.server2, cls.state2 = laser_sim.serve_in_thread(LASER_PORT + 1)
        cls.log = logging.getLogger("test")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.server2.shutdown()
        cls.server2.server_close()

    def _make_device(self, index: int = 0, port: int = LASER_PORT):
        cfg = {
            "name": f"T{index + 1}",
            "enabled": True,
            "transport": "socket",
            "port": f"127.0.0.1:{port}",
            "baudrate": 19200,
            "protocol": "ultimate",      # 测试里两台都用 Ultimate 仿真器
            "timeout_ms": 800,
            "retries": 2,
        }
        dev = LaserDevice(index, f"T{index + 1}", cfg, dummy_bus(), self.log)
        dev.start()
        deadline = time.time() + 5
        while dev.state != DeviceState.READY and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(dev.state, DeviceState.READY, f"设备未就绪: {dev.last_error}")
        return dev

    def test_probe_vars_exist(self):
        dev = self._make_device()
        try:
            res = dev.submit(make_probe_job(), ttl=5).result(timeout=6)
            self.assertTrue(res.ok, res.message)
        finally:
            dev.shutdown()

    def test_setvars_only_does_not_start_marking(self):
        """只下发变量，不能触发打标（打标计数必须保持不变）。"""
        dev = self._make_device()
        try:
            before = self.state.snapshot()["counter"]
            res = dev.submit(make_setvars_job(1001, 7, 4), ttl=10).result(timeout=12)
            self.assertTrue(res.ok, res.message)
            snap = self.state.snapshot()
            self.assertEqual(snap["S1"], "1001")
            self.assertEqual(snap["S2"], "0007")
            self.assertEqual(snap["counter"], before, "不应触发打标")
        finally:
            dev.shutdown()

    def test_pad_width(self):
        dev = self._make_device()
        try:
            res = dev.submit(make_setvars_job(7, 3, 4), ttl=10).result(timeout=12)
            self.assertTrue(res.ok, res.message)
            snap = self.state.snapshot()
            self.assertEqual(snap["S1"], "0007")
            self.assertEqual(snap["S2"], "0003")
        finally:
            dev.shutdown()

    def test_two_devices_in_parallel(self):
        d1 = self._make_device(0, LASER_PORT)
        d2 = self._make_device(1, LASER_PORT + 1)
        try:
            t0 = time.time()
            f1 = d1.submit(make_setvars_job(2001, 9, 4), ttl=10)
            f2 = d2.submit(make_setvars_job(2001, 9, 4), ttl=10)
            ok1 = f1.result(timeout=12).ok
            ok2 = f2.result(timeout=12).ok
            elapsed = time.time() - t0
            self.assertTrue(ok1 and ok2)
            self.assertEqual(self.state.snapshot()["S2"], "0009")
            self.assertEqual(self.state2.snapshot()["S2"], "0009")
            self.assertLess(elapsed, 1.0, f"两台下发疑似串行，耗时 {elapsed:.2f}s")
        finally:
            d1.shutdown()
            d2.shutdown()


class TestPlcSim(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.state = plc_sim.serve_in_thread(PLC_PORT)
        cls.client = ModbusTcpClient("127.0.0.1", PLC_PORT, 1, 1.0)
        cls.client.connect()

    @classmethod
    def tearDownClass(cls):
        cls.client.close()
        cls.server.shutdown()
        cls.server.server_close()

    def test_read_block(self):
        regs = self.client.read_holding(0, R.REG_COUNT)
        self.assertEqual(len(regs), R.REG_COUNT)

    def test_joint_signal(self):
        seq = self.state.joint_pulse()
        regs = self.client.read_holding(0, R.REG_COUNT)
        self.assertEqual(R.to_dint(regs, R.OFF_JOINT_SEQ), seq)

    def test_print_signal(self):
        seq = self.state.print_pulse(3)
        regs = self.client.read_holding(0, R.REG_COUNT)
        self.assertEqual(R.to_dint(regs, R.OFF_PRINT_SEQ), seq)

    def test_write_back(self):
        s1_hi, s1_lo = R.from_dint(12)
        s2_hi, s2_lo = R.from_dint(34)
        block = [77, R.ST_SENDING | R.ST_COMM_OK, 0, s1_hi, s1_lo, s2_hi, s2_lo, 0]
        self.client.write_registers(R.OFF_SW_HEARTBEAT, block)
        regs = self.client.read_holding(0, R.REG_COUNT)
        self.assertEqual(regs[R.OFF_SW_HEARTBEAT], 77)
        self.assertEqual(R.to_dint(regs, R.OFF_CUR_S1), 12)
        self.assertEqual(R.to_dint(regs, R.OFF_CUR_S2), 34)
        self.assertTrue(regs[R.OFF_STATUS] & R.ST_SENDING)


class _VJ7320Handler(socketserver.BaseRequestHandler):
    """模拟 7320 的输入解析脚本：收到 VV 开头的行回 VOK，并记录原始字节。"""

    def handle(self) -> None:
        buf = b""
        while True:
            try:
                chunk = self.request.recv(256)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b"\r\n" in buf:
                line, buf = buf.split(b"\r\n", 1)
                self.server.received.append(line + b"\r\n")   # type: ignore[attr-defined]
                if line.startswith(b"VV"):
                    try:
                        self.request.sendall(b"VOK\r\n")
                    except OSError:
                        return


class _VJ7320Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        self.received: list[bytes] = []


class TestVJ7320(unittest.TestCase):
    """激光机2（7320）：VV+4+4 定长下发，只认 VOK，不发任何控制命令。"""

    @classmethod
    def setUpClass(cls):
        cls.server = _VJ7320Server(("127.0.0.1", 17791), _VJ7320Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.log = logging.getLogger("vj7320")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def _make_device(self):
        cfg = {
            "name": "激光机2", "enabled": True, "transport": "socket",
            "port": "127.0.0.1:17791", "baudrate": 19200, "framing": "8N1",
            "protocol": "vj7320", "timeout_ms": 800, "retries": 1,
        }
        dev = LaserDevice(1, "激光机2", cfg, dummy_bus(), self.log)
        dev.start()
        deadline = time.time() + 5
        while dev.state != DeviceState.READY and time.time() < deadline:
            time.sleep(0.05)
        return dev

    def test_frame_and_reply(self):
        self.server.received.clear()
        dev = self._make_device()
        try:
            self.assertTrue(dev.is_legacy)
            # 7320 没有版本查询：连上时不应发任何字节
            time.sleep(0.4)
            self.assertEqual(self.server.received, [], f"不该发握手命令：{self.server.received}")

            res = dev.submit(make_setvars_job(2, 1, 4), ttl=5).result(timeout=6)
            self.assertTrue(res.ok, res.message)
            self.assertEqual(self.server.received[-1], b"VV00020001\r\n")
            self.assertEqual(dev.last_vars, ("0002", "0001"))

            # 探活 = 重发同样的变量，仍然只发 VV 帧
            dev._idle_health_check()
            self.assertEqual(self.server.received[-1], b"VV00020001\r\n")
            self.assertEqual(dev.state, DeviceState.READY)
            for frame in self.server.received:
                self.assertTrue(frame.startswith(b"VV"), f"出现了非 VV 命令：{frame}")
                self.assertNotIn(b"Start", frame)
        finally:
            dev.shutdown()

    def test_probe_job_friendly(self):
        dev = self._make_device()
        try:
            res = dev.submit(make_probe_job(), ttl=5).result(timeout=6)
            self.assertTrue(res.ok, res.message)
            self.assertIn("VJ7320", res.message)
        finally:
            dev.shutdown()


class _SilentVVHandler(socketserver.BaseRequestHandler):
    """收 VV 但一条都不回：模拟“7320 连发时只回一条 / 干脆不回”。"""

    def handle(self) -> None:
        buf = b""
        while True:
            try:
                chunk = self.request.recv(256)
            except OSError:
                return
            if not chunk:
                return
            buf += chunk
            while b"\r\n" in buf:
                line, buf = buf.split(b"\r\n", 1)
                self.server.got.append(line)      # type: ignore[attr-defined]


class _SilentVVServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler):
        super().__init__(addr, handler)
        self.got: list[bytes] = []


class TestVJ7320NoAck(unittest.TestCase):
    """7320 不等应答：不回 VOK 也算成功，连发不误判断线。"""

    @classmethod
    def setUpClass(cls):
        cls.server = _SilentVVServer(("127.0.0.1", 17793), _SilentVVHandler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.log = logging.getLogger("vj7320-noack")

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_rapid_sends_without_ack(self):
        self.server.got.clear()
        cfg = {
            "name": "激光机2", "enabled": True, "transport": "socket",
            "port": "127.0.0.1:17793", "baudrate": 19200, "framing": "8N1",
            "protocol": "vj7320", "legacy_ack": False, "legacy_gap_ms": 5,
            "timeout_ms": 800, "retries": 1,
        }
        dev = LaserDevice(1, "激光机2", cfg, dummy_bus(), self.log)
        dev.start()
        try:
            deadline = time.time() + 5
            while dev.state != DeviceState.READY and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual(dev.state, DeviceState.READY)

            for s2 in range(1, 6):
                res = dev.submit(make_setvars_job(3, s2, 4), ttl=5).result(timeout=6)
                self.assertTrue(res.ok, f"S2={s2} 失败：{res.message}")

            # 全部真实写到了“机器”，且机器一条都没回，仍然判成功、链路保持就绪
            self.assertEqual(self.server.got, [
                b"VV00030001", b"VV00030002", b"VV00030003",
                b"VV00030004", b"VV00030005",
            ])
            self.assertEqual(dev.state, DeviceState.READY, "不应因为没回 VOK 判故障")
            self.assertEqual(dev.consecutive_failures, 0)
        finally:
            dev.shutdown()


class TestSendIndependence(unittest.TestCase):
    """一台设备卡住/失败，不能拖住另一台（总超时而非逐台累加）。"""

    def test_slow_device_does_not_block_fast_one(self):
        from concurrent.futures import Future

        from laserbridge.coordinator import PrintCoordinator
        from laserbridge.jobs import JobResult
        from laserbridge.state import MachineState, StateStore

        store = StateStore(MachineState(s1=1, s2=1))
        log = logging.getLogger("indep")

        def make_dev(index: int, done: bool):
            fut = Future()
            if done:
                fut.set_result(JobResult(True, "ok"))

            def submit(job, ttl=15.0, _f=fut):
                return _f

            return types.SimpleNamespace(
                index=index, enabled=True, state=DeviceState.READY,
                name=f"设备{index + 1}", submit=submit,
            )

        fast = make_dev(0, True)
        slow = make_dev(1, False)      # 永远不返回，模拟卡死
        coord = PrintCoordinator([fast, slow], store, dummy_bus(), log,
                                 {"send_timeout_s": 1.0}, pad_width=4)
        st = store.snapshot()

        started = time.monotonic()
        delivered = coord._send_values(st, "test")
        cost = time.monotonic() - started

        self.assertTrue(delivered, "快的设备成功了，整体就应算下发成功")
        self.assertLess(cost, 1.4, f"被慢设备拖住：{cost:.2f}s（应受总超时 1.0s 约束）")


class TestFraming(unittest.TestCase):
    def test_parse_framing(self):
        from laserbridge.transport import parse_framing

        self.assertEqual(parse_framing("8N1"), (8, "N", 1))
        self.assertEqual(parse_framing("7e1"), (7, "E", 1))
        self.assertEqual(parse_framing("8O2"), (8, "O", 2))
        self.assertEqual(parse_framing("乱写"), (8, "N", 1))
        self.assertEqual(parse_framing(None), (8, "N", 1))


class TestRegisterHelpers(unittest.TestCase):
    def test_dint_roundtrip(self):
        for value in (0, 1, 65535, 65536, 123456789, -1, -100000):
            hi, lo = R.from_dint(value)
            self.assertEqual(R.to_dint([hi, lo], 0), value)

    def test_format_var(self):
        self.assertEqual(R.format_var(1, 4), "0001")
        self.assertEqual(R.format_var(0, 4), "0000")
        self.assertEqual(R.format_var(42, 4), "0042")
        self.assertEqual(R.format_var(12345, 4), "12345")
        self.assertEqual(R.format_var(7, 0), "7")


if __name__ == "__main__":
    unittest.main()


class _SilentHandler(socketserver.BaseRequestHandler):
    """只收不回：模拟“串口能打开，但对面不是激光机”。"""

    def handle(self) -> None:
        while True:
            try:
                data = self.request.recv(1024)
            except OSError:
                return
            if not data:
                return


class _SilentServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class TestSilentPeer(unittest.TestCase):
    """关键回归：端口打得开但设备不应答，必须判“故障”，不能显示就绪。"""

    def setUp(self):
        self.log = logging.getLogger("silent")
        self.server = _SilentServer(("127.0.0.1", 17790), _SilentHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def test_silent_port_is_error_not_ready(self):
        cfg = {
            "name": "假设备", "enabled": True, "transport": "socket",
            "port": "127.0.0.1:17790", "baudrate": 19200,
            "timeout_ms": 800, "retries": 2, "probe_timeout_ms": 400, "reconnect_s": 5.0,
        }
        dev = LaserDevice(0, "假设备", cfg, dummy_bus(), self.log)
        dev.start()
        seen = set()
        end = time.time() + 4.0
        while time.time() < end:
            seen.add(dev.state)
            time.sleep(0.02)
        dev.shutdown()

        self.assertNotIn(DeviceState.READY, seen, f"假设备被判成就绪了：{seen}")
        self.assertIn(DeviceState.ERROR, seen)
        self.assertIn("无应答", dev.last_error)
        # 5 秒退避：4 秒观察窗口内只应尝试 1 次，不应疯狂刷新
        self.assertEqual(dev.consecutive_failures, 1, f"退避失效，试了 {dev.consecutive_failures} 次")
