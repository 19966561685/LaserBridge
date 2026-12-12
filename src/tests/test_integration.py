"""链路与协议测试：真实链路代码 + 两个仿真器，不使用任何硬件。

运行：python -m unittest tests.test_integration -v
"""

from __future__ import annotations

import logging
import pathlib
import sys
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
