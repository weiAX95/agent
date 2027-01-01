"""每个模型上游独享的进程内熔断器，同步与异步发送共用状态。"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from threading import Lock
from typing import Literal


Outcome = Literal["success", "failure", "neutral"]


class Permit:
    """一次物理调用的许可。取消、异常退出也应在 finally 中以 neutral 兜底。"""

    def __init__(self, breaker: CircuitBreaker, generation: int) -> None:
        self._breaker = breaker
        self._generation = generation
        self._done = False

    def finish(self, outcome: Outcome) -> None:
        """只接受首个有效结果，重复关闭响应流不会再次计数。"""
        if outcome not in ("success", "failure", "neutral"):
            raise ValueError("熔断器调用结果无效")
        self._breaker._finish(self, outcome)


class CircuitBreaker:
    """按完成顺序计算连续失败，冷却后借下一次真实请求进行单次探测。"""

    def __init__(
        self,
        threshold: int = 3,
        cooldown: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if type(threshold) is not int or threshold < 1:
            raise ValueError("熔断阈值必须是正整数")
        if type(cooldown) not in (int, float) or not 0 < cooldown <= sys.float_info.max:
            raise ValueError("熔断冷却时间必须是有限正数")
        if not callable(clock):
            raise ValueError("熔断器需要单调时钟")
        self._threshold = threshold
        self._cooldown = cooldown
        self._clock = clock
        self._lock = Lock()
        self._generation = 0
        self._state = "closed"
        self._failures = 0
        self._retry_at = 0.0

    def acquire(self) -> Permit | None:
        """只在申请和结算时持锁，网络调用期间不占锁。"""
        with self._lock:
            if self._state == "half_open":
                return None
            if self._state == "open":
                if self._clock() < self._retry_at:
                    return None
                # 选出唯一探测者，直到它归还许可前拒绝其它请求。
                self._state = "half_open"
            return Permit(self, self._generation)

    def _finish(self, permit: Permit, outcome: Outcome) -> None:
        with self._lock:
            if permit._done or permit._generation != self._generation:
                return
            permit._done = True
            if outcome == "success":
                self._failures = 0
                self._state = "closed"
                return
            if outcome == "failure":
                self._failures += 1
            # 普通取消不改变连续失败数。探测被取消则重新冷却，不能据此恢复流量。
            if self._state == "half_open" or self._failures >= self._threshold:
                self._state = "open"
                self._retry_at = self._clock() + self._cooldown
                # 熔断前已发出的请求可能晚于探测返回，不得干扰新一代状态。
                self._generation += 1

    def snapshot(self) -> dict[str, str | int | float]:
        """只暴露当前健康度，不保留请求、响应或异常原文。"""
        with self._lock:
            remaining = self._retry_at - self._clock() if self._state == "open" else 0.0
            return {
                "state": self._state,
                "failures": self._failures,
                "retry_after_seconds": max(0.0, remaining),
            }
