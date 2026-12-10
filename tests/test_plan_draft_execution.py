"""A draft Run must outlive its worker and reject a result past its deadline."""

import asyncio
import threading
import unittest
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from api import plan_draft_run as execution
from api.run_storage import new_plan_draft_run
from src.agent.run_policy import RunLimitError, RunStatus


class PlanDraftExecutionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.owner = uuid.uuid4()
        self.db = SimpleNamespace(add=Mock(), commit=AsyncMock(), rollback=AsyncMock())
        self.admission = SimpleNamespace(admit=AsyncMock(), after_execution=AsyncMock())
        self.run = None

        def create_run(*args, **kwargs):
            self.run = new_plan_draft_run(*args, **kwargs)
            return self.run

        async def transition(_db, run_id, expected, target, **_kwargs):
            self.assertEqual(run_id, self.run.id)
            if self.run.status != expected:
                return False
            self.run.status = target
            return True

        self.patches = ExitStack()
        self.addCleanup(self.patches.close)
        self.patches.enter_context(patch.object(execution, "new_plan_draft_run", side_effect=create_run))
        self.transition = self.patches.enter_context(patch.object(
            execution, "transition_run", new=AsyncMock(side_effect=transition)))

    async def test_cancel_waits_for_sync_worker_before_terminal_and_budget_release(self):
        started = asyncio.Event()
        release = threading.Event()
        exited = threading.Event()
        loop = asyncio.get_running_loop()

        def generator(_request):
            loop.call_soon_threadsafe(started.set)
            try:
                if not release.wait(timeout=5):
                    raise AssertionError("test did not release the worker barrier")
                return "worker result"
            finally:
                exited.set()

        task = asyncio.create_task(execution.generate_metered_plan_draft(
            self.db, self.owner, object(), generator, self.admission))
        cancelled = False
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            task.cancel()
            # Yield a complete event-loop turn so the cancelled owner can handle it.
            await asyncio.sleep(0)
            self.admission.after_execution.assert_not_awaited()
            self.assertFalse(exited.is_set())
            self.assertEqual(self.run.status, RunStatus.RUNNING)
            self.assertFalse(task.done(), "Run finalization must await the live worker")
        finally:
            release.set()
            try:
                await asyncio.wait_for(task, timeout=3)
            except asyncio.CancelledError:
                cancelled = True
            await asyncio.to_thread(exited.wait, 1)

        self.assertTrue(cancelled)
        self.assertTrue(exited.is_set())
        self.assertEqual(self.run.status, RunStatus.CANCELLED)
        self.admission.after_execution.assert_awaited_once_with(self.db, self.run.id, self.owner)

    async def test_late_sync_result_is_timed_out_instead_of_succeeded(self):
        wait = threading.Event()

        def generator(_request):
            wait.wait(timeout=0.03)
            return "late result"

        with patch.object(execution, "PLAN_DRAFT_TIMEOUT_SECONDS", 0.01):
            with self.assertRaises(RunLimitError) as raised:
                await execution.generate_metered_plan_draft(
                    self.db, self.owner, object(), generator, self.admission)

        self.assertEqual(raised.exception.code, "RUN_DEADLINE_EXCEEDED")
        self.assertEqual(self.run.status, RunStatus.TIMED_OUT)
        self.assertFalse(any(call.args[3] == RunStatus.SUCCEEDED
                             for call in self.transition.await_args_list))
        self.admission.after_execution.assert_awaited_once_with(self.db, self.run.id, self.owner)


if __name__ == "__main__":
    unittest.main()
