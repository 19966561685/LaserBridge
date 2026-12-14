"""任务：只下发变量（SetVars），不启动 / 不停止激光机。

激光机由硬件触发自行打码，上位机只负责在信号到来时把 S1/S2 准备好。
SetVars 是幂等命令，失败可以安全重试。
"""

from __future__ import annotations

from . import registers
from .device import JobResult, LaserDevice
from .protocol import error_name


def make_setvars_job(s1: int, s2: int, pad_width: int = 0, reason: str = ""):
    """生成一个“下发变量”任务。"""
    s1_text = registers.format_var(s1, pad_width)
    s2_text = registers.format_var(s2, pad_width)

    def job(dev: LaserDevice) -> JobResult:
        res = dev._send("SetVars", ["S1", s1_text, "S2", s2_text])  # noqa: SLF001
        if not res.ok:
            return JobResult(
                False,
                f"SetVars 被拒绝：{error_name(res.code)}",
                dev._err_nak(),  # noqa: SLF001
            )
        suffix = f"（{reason}）" if reason else ""
        return JobResult(True, f"已下发 S1={s1_text} S2={s2_text}{suffix}")

    return job


def make_probe_job():
    """连接后自检：变量名里必须能找到 S1 与 S2。"""

    def job(dev: LaserDevice) -> JobResult:
        if getattr(dev, "is_legacy", False):
            return JobResult(
                True,
                "VJ7320 无变量查询命令；下发收到 VOK 即表示 S1/S2 已写入",
            )
        r = dev._send("GetVarNames")
        if not r.ok:
            return JobResult(False, f"GetVarNames 失败：{error_name(r.code)}", dev._err_nak())
        names = {n.strip().upper() for n in r.args}
        missing = [n for n in ("S1", "S2") if n not in names]
        if missing:
            return JobResult(
                False,
                f"模板中缺少变量 {missing}（现有：{sorted(names)}）",
                registers.ERR_VAR_MISSING,
            )
        vals = dev._send("GetVars", ["S1", "S2"])
        detail = "；".join(vals.args) if vals.ok else ""
        return JobResult(True, f"变量自检通过 {detail}".strip())

    return job


def make_status_job():
    """读一次激光机状态，用于诊断。"""

    def job(dev: LaserDevice) -> JobResult:
        st = dev._send("GetStatusCode")
        if not st.ok:
            return JobResult(False, f"读取状态失败：{error_name(st.code)}", dev._err_nak())
        code = st.args[0] if st.args else "?"
        return JobResult(code != "-1", f"StatusCode={code}")

    return job
