"""Cooperative limits shared by a plan's worker and its physical requests."""

import asyncio
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event

from src.agent.run_policy import RunLimitError


@dataclass
class PlanDraftExecution:
    deadline: float
    cancelled: Event = field(default_factory=Event)

    def check_active(self):
        if self.cancelled.is_set():
            raise asyncio.CancelledError
        if time.monotonic() >= self.deadline:
            raise RunLimitError("RUN_DEADLINE_EXCEEDED")


active_plan_draft_execution: ContextVar[PlanDraftExecution | None] = ContextVar(
    "active_plan_draft_execution", default=None,
)


def check_plan_draft_active():
    execution = active_plan_draft_execution.get()
    if execution is not None:
        execution.check_active()
