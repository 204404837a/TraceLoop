"""Independent K1–K4 verifier for one fixed service instance."""
from __future__ import annotations

import time
from threading import Event
from typing import Callable, NoReturn

from startup import checks
from startup.processes import Instance


SAMPLE_INTERVAL = 5.0
READY_TIMEOUT = 60.0
NAMES = ("目标进程", "端口归属", "接口响应", "持续可用")


class VerificationError(RuntimeError):
    """A safe reason why this instance cannot be delivered."""


class PortTaken(VerificationError):
    """A different listener appeared after the preflight check."""


def pending() -> list[dict]:
    return [dict(id=f"K{i}", name=name, status="PENDING", detail="等待本次启动的证据。")
            for i, name in enumerate(NAMES, 1)]


def verify(instance: Instance, probe: checks.Probe | None, cancel: Event, deadline: float,
           record: Callable[[int, str, str, int], None]) -> bool:
    """Return True only for three complete samples. Missing evidence stays unknown."""
    ready_by = min(deadline, time.monotonic() + READY_TIMEOUT)
    samples = 0
    bound = False
    started = None
    detail = "尚未收到符合约定的响应。"

    def fail(index: int, reason: str, error=VerificationError) -> NoReturn:
        record(index, "FAIL", reason, samples)
        if samples and index != 4:
            record(4, "FAIL", "观察期间实例、监听或响应已变化。", samples)
        raise error(reason)

    def inspect() -> bool:
        if cancel.is_set():
            raise VerificationError("启动已取消。")
        owner = checks.listener(instance.port, instance.pid)
        if owner == "other" and not bound:
            fail(2, "候选端口已被其他进程抢占。", PortTaken)
        if not instance.alive():
            fail(1, instance.exit_reason())
        if owner == "exposed":
            fail(2, "检测到目标进程对外监听，已中止本地验收。")
        if owner == "unknown":
            record(2, "UNKNOWN", "系统未提供可验证的端口归属。", samples)
            raise VerificationError("无法读取端口归属，未访问未知服务。")
        if owner != "owned" and bound:
            fail(2, "主端口已不属于本次进程。")
        return owner == "owned"

    if not instance.alive():
        fail(1, instance.exit_reason())
    record(1, "PASS", f"已核对 PID {instance.pid} 和本次进程创建时间。", 0)
    while time.monotonic() < deadline:
        if not inspect():
            if time.monotonic() >= ready_by:
                fail(2, "等待主服务端口监听超时。")
            cancel.wait(.2)
            continue
        if not bound:
            bound = True
            record(2, "PASS", f"本机端口 {instance.port} 由 PID {instance.pid} 监听。", 0)
        if probe is None:
            record(3, "UNKNOWN", "项目未声明唯一可信的只读探测路径，未发送请求。", 0)
            record(4, "UNKNOWN", "缺少就绪响应，无法验证持续可用。", 0)
            return False
        if not samples and time.monotonic() >= ready_by:
            fail(3, detail)
        ok, detail = checks.response(instance.port, probe, instance.marker)
        inspect()
        if not samples and time.monotonic() > ready_by:
            fail(3, "等待约定的接口响应超时。")
        if not ok:
            if samples:
                fail(3, detail)
            cancel.wait(.5)
            continue

        now = time.monotonic()
        if now >= deadline:
            break
        samples += 1
        if started is None:
            started = now
            record(3, "PASS", detail, samples)
        elapsed = now - started
        record(4, "PASS" if samples == 3 else "PENDING",
               f"第 {samples}/3 次通过，已观察 {elapsed:.1f} 秒，进程、端口和响应均匹配。", samples)
        if samples == 3:
            return True
        cancel.wait(min(SAMPLE_INTERVAL, deadline - now))
    fail(4, "已用完本次启动的主动执行时间。")
