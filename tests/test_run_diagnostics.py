"""Gateway request inspection covers ownership, retries and unknown billing."""

import unittest
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from fastapi import FastAPI
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api.auth import get_current_user
from api.base import Base
from api.db import get_db
from api.models import (
    ChatMessage, ChatRunEvent, ChatSession, GatewayBudgetAccount,
    GatewayBudgetAdjustment, GatewayBudgetReservation, GatewayModelCall,
    GatewayPriceVersion, GatewayUsageEvent, ToolAuditEvent, User,
)
from api.routers.run_diagnostics import recent_router, router
from api.run_storage import new_plan_draft_run, new_run
from src.agent.run_policy import RunLimits


class RunDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(self.engine.sync_engine, "connect")
        def enable_foreign_keys(connection, _record):
            connection.execute("PRAGMA foreign_keys=ON")

        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.owner, self.other, self.session_id, self.request_id, self.message_id = (
            uuid.uuid4() for _ in range(5)
        )
        self.app = FastAPI()
        self.app.include_router(router)
        self.app.include_router(recent_router)

        async def test_db():
            async with self.sessions() as db:
                yield db

        self.app.dependency_overrides[get_db] = test_db
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": str(self.owner)}
        now = datetime.now(UTC)
        async with self.sessions() as db:
            db.add_all([
                User(id=self.owner, username="diagnostics-owner", hashed_password="test"),
                User(id=self.other, username="diagnostics-other", hashed_password="test"),
            ])
            await db.flush()
            db.add(ChatSession(id=self.session_id, owner_id=self.owner, title="诊断测试",
                               checkpoint_thread_id=str(self.session_id)))
            await db.flush()
            db.add(ChatMessage(
                id=self.message_id, session_id=self.session_id, request_id=self.request_id,
                seq=1, role="assistant", status="streaming",
                content="private prompt and answer must not leak",
            ))
            await db.flush()
            run = new_run(self.owner, self.session_id, self.request_id,
                          self.message_id, RunLimits(), now=now)
            self.run_id = run.id
            db.add(run)
            db.add(ChatRunEvent(
                id=uuid.uuid4(), message_id=self.message_id, sequence=1,
                stage="research", status="started", summary="开始查找资料", sources=[],
            ))
            db.add(GatewayPriceVersion(
                id="diag-price", provider="test", model="model", currency="USD",
                input_per_million=Decimal("2"), output_per_million=Decimal("10"),
                cached_input_per_million=Decimal("0"), effective_at=now - timedelta(days=1),
            ))
            await db.flush()
            self.failed_id, self.succeeded_id = uuid.uuid4(), uuid.uuid4()
            self.corrected_event_id = uuid.uuid4()
            db.add_all([
                GatewayModelCall(
                    id=self.failed_id, run_id=run.id, owner_id=self.owner,
                    provider="test", model="model", status="failed", trace_id="trace-one",
                    started_at=now, finished_at=now + timedelta(milliseconds=50),
                    price_version_id="diag-price",
                ),
                GatewayModelCall(
                    id=self.succeeded_id, run_id=run.id, owner_id=self.owner,
                    provider="test", model="model", status="succeeded", trace_id="trace-one",
                    started_at=now + timedelta(milliseconds=60),
                    finished_at=now + timedelta(milliseconds=200),
                    price_version_id="diag-price",
                ),
            ])
            await db.flush()
            db.add_all([
                GatewayUsageEvent(
                    id=uuid.uuid4(), call_id=self.failed_id, event_key="transport",
                    status="failed", source="transport", created_at=now,
                ),
                GatewayUsageEvent(
                    id=uuid.uuid4(), call_id=self.succeeded_id, event_key="provider",
                    status="succeeded", source="provider", input_tokens=1_000_000,
                    output_tokens=0, cached_input_tokens=0, price_version_id="diag-price",
                    currency="USD", cost=Decimal("2.000000000000"),
                    created_at=now + timedelta(milliseconds=200),
                ),
                GatewayUsageEvent(
                    id=self.corrected_event_id, call_id=self.succeeded_id,
                    event_key="provider-correction", status="succeeded", source="provider",
                    input_tokens=1_000_000, output_tokens=100_000,
                    cached_input_tokens=0, price_version_id="diag-price",
                    currency="USD", cost=Decimal("3.000000000000"),
                    created_at=now + timedelta(milliseconds=210),
                ),
            ])
            await db.commit()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def get_diagnostics(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test",
        ) as client:
            return await client.get(
                f"/api/sessions/{self.session_id}/requests/{self.request_id}/diagnostics"
            )

    async def get_metrics(self, run_id=None):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test",
        ) as client:
            return await client.get(f"/api/runs/{run_id or self.run_id}/metrics")

    async def test_metrics_expose_safe_latest_usage_and_keep_unknown_totals_null(self):
        response = await self.get_metrics()
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(set(data), {
            "run_id", "run_kind", "status", "call_count", "usage_known_call_count",
            "unknown_usage_call_count", "known_input_tokens", "known_output_tokens",
            "input_tokens", "output_tokens", "costs_by_currency", "priced_call_count",
            "unknown_cost_call_count", "models", "price_version_ids",
        })
        self.assertEqual((data["run_id"], data["run_kind"], data["status"]),
                         (str(self.run_id), "chat", "created"))
        self.assertEqual((data["call_count"], data["usage_known_call_count"],
                          data["unknown_usage_call_count"]), (2, 1, 1))
        self.assertEqual((data["known_input_tokens"], data["known_output_tokens"]),
                         (1_000_000, 100_000))
        self.assertIsNone(data["input_tokens"])
        self.assertIsNone(data["output_tokens"])
        self.assertEqual((data["priced_call_count"], data["unknown_cost_call_count"]), (1, 1))
        self.assertEqual(Decimal(data["costs_by_currency"]["USD"]), Decimal("3"))
        self.assertEqual(data["models"], ["model"])
        self.assertEqual(data["price_version_ids"], ["diag-price"])
        self.assertNotIn("private prompt", response.text)
        self.assertNotIn("trace-one", response.text)
        self.assertNotIn(str(self.succeeded_id), response.text)

    async def test_metrics_count_unpriced_usage_and_ignore_estimates_and_transport_tokens(self):
        now = datetime.now(UTC) + timedelta(seconds=1)
        async with self.sessions() as db:
            failed = await db.get(GatewayModelCall, self.failed_id)
            failed.price_version_id = None
            failed.model = "unpriced-model"
            db.add_all([
                GatewayUsageEvent(
                    id=uuid.uuid4(), call_id=self.failed_id, event_key="late-provider",
                    source="provider", status="failed", input_tokens=41, output_tokens=17,
                    created_at=now,
                ),
                GatewayUsageEvent(
                    id=uuid.uuid4(), call_id=self.succeeded_id, event_key="estimated",
                    source="provider", status="succeeded", is_estimated=True,
                    input_tokens=9_000_000, output_tokens=9_000_000,
                    price_version_id="diag-price", currency="USD", cost=Decimal("99"),
                    created_at=now + timedelta(seconds=1),
                ),
                GatewayUsageEvent(
                    id=uuid.uuid4(), call_id=self.failed_id, event_key="transport-tokens",
                    source="transport", status="failed", input_tokens=999, output_tokens=999,
                    created_at=now + timedelta(seconds=2),
                ),
            ])
            await db.commit()
        data = (await self.get_metrics()).json()["data"]
        self.assertEqual((data["usage_known_call_count"], data["unknown_usage_call_count"]), (2, 0))
        self.assertEqual((data["input_tokens"], data["output_tokens"]), (1_000_041, 100_017))
        self.assertEqual((data["known_input_tokens"], data["known_output_tokens"]), (1_000_041, 100_017))
        self.assertEqual((data["priced_call_count"], data["unknown_cost_call_count"]), (1, 1))
        self.assertEqual(Decimal(data["costs_by_currency"]["USD"]), Decimal("3"))
        self.assertEqual(data["models"], ["model", "unpriced-model"])

    async def test_metrics_latest_partial_provider_receipt_does_not_reuse_old_complete_usage(self):
        async with self.sessions() as db:
            db.add(GatewayUsageEvent(
                id=uuid.uuid4(), call_id=self.succeeded_id, event_key="partial-correction",
                source="provider", status="succeeded", input_tokens=9, output_tokens=None,
                created_at=datetime.now(UTC) + timedelta(seconds=2),
            ))
            await db.commit()
        data = (await self.get_metrics()).json()["data"]
        self.assertEqual((data["usage_known_call_count"], data["unknown_usage_call_count"]), (0, 2))
        self.assertEqual((data["known_input_tokens"], data["known_output_tokens"]), (9, 0))
        self.assertIsNone(data["input_tokens"])
        self.assertIsNone(data["output_tokens"])
        # token 回执独立选择，费用仍采用既有已确认账单。
        self.assertEqual(Decimal(data["costs_by_currency"]["USD"]), Decimal("3"))

    async def test_metrics_keep_currencies_separate_and_list_price_snapshots(self):
        now = datetime.now(UTC) + timedelta(seconds=1)
        async with self.sessions() as db:
            db.add(GatewayPriceVersion(
                id="diag-cny-price", provider="test", model="model", currency="CNY",
                input_per_million=Decimal("2"), output_per_million=Decimal("10"),
                cached_input_per_million=Decimal("0"), effective_at=now,
            ))
            await db.flush()
            call = await db.get(GatewayModelCall, self.failed_id)
            call.price_version_id = "diag-cny-price"
            db.add(GatewayUsageEvent(
                id=uuid.uuid4(), call_id=self.failed_id, event_key="late-cny-provider",
                source="provider", status="failed", input_tokens=10_000, output_tokens=500,
                price_version_id="diag-cny-price", currency="CNY", cost=Decimal("0.025"),
                created_at=now,
            ))
            await db.commit()
        data = (await self.get_metrics()).json()["data"]
        self.assertEqual(set(data["costs_by_currency"]), {"USD", "CNY"})
        self.assertTrue(all(isinstance(amount, str) for amount in data["costs_by_currency"].values()))
        self.assertEqual(Decimal(data["costs_by_currency"]["USD"]), Decimal("3"))
        self.assertEqual(Decimal(data["costs_by_currency"]["CNY"]), Decimal("0.025"))
        self.assertEqual((data["priced_call_count"], data["unknown_cost_call_count"]), (2, 0))
        self.assertEqual(data["price_version_ids"], ["diag-cny-price", "diag-price"])

    async def test_metrics_support_zero_call_drafts_without_session_or_fabricated_usage(self):
        async with self.sessions() as db:
            run = new_plan_draft_run(self.owner, uuid.uuid4(), RunLimits(max_steps=1))
            db.add(run)
            await db.commit()
        data = (await self.get_metrics(run.id)).json()["data"]
        self.assertEqual((data["run_kind"], data["call_count"]), ("plan_draft", 0))
        self.assertEqual((data["input_tokens"], data["output_tokens"]), (0, 0))
        self.assertEqual(data["costs_by_currency"], {})
        self.assertEqual(data["models"], [])
        self.assertEqual(data["price_version_ids"], [])

    async def test_metrics_require_authentication_and_hide_other_or_missing_runs(self):
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": str(self.other)}
        other = await self.get_metrics()
        missing = await self.get_metrics(uuid.uuid4())
        self.assertEqual((other.status_code, missing.status_code), (404, 404))
        self.assertEqual(other.json(), missing.json())
        self.app.dependency_overrides.pop(get_current_user)
        self.assertEqual((await self.get_metrics()).status_code, 401)

    async def test_tool_events_are_scoped_and_contain_only_audit_metadata(self):
        call_id = uuid.uuid4()
        async with self.sessions.begin() as db:
            for owner in (self.owner, self.other):
                db.add(ToolAuditEvent(
                    run_id=self.run_id, owner_id=owner, phase="end", scope="research",
                    call_id=call_id if owner == self.owner else uuid.uuid4(),
                    tool_name="fetch_webpage", outcome="denied", elapsed_ms=7, output_bytes=0,
                ))
        response = await self.get_diagnostics()
        item, = response.json()["data"]["tool_events"]
        self.assertEqual(item["call_id"], str(call_id))
        self.assertEqual(item["outcome"], "denied")
        self.assertEqual(set(item), {"call_id", "tool_name", "scope", "phase", "outcome",
                                     "elapsed_ms", "output_bytes", "created_at"})
        self.assertNotIn("private prompt", response.text)

    async def test_owner_sees_each_attempt_and_unknown_cost(self):
        response = await self.get_diagnostics()
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual(data["run"]["run_id"], str(self.run_id))
        self.assertEqual(data["steps"][0]["stage"], "research")
        self.assertEqual([call["status"] for call in data["calls"]], ["failed", "succeeded"])
        self.assertEqual(data["calls"][0]["duration_ms"], 50)
        self.assertIsNone(data["calls"][0]["usage_events"][0]["cost"])
        self.assertIsNone(data["calls"][0]["selected_cost_event_id"])
        self.assertEqual(data["calls"][1]["selected_cost_event_id"],
                         str(self.corrected_event_id))
        self.assertEqual(data["summary"]["unknown_cost_call_count"], 1)
        self.assertEqual(Decimal(data["summary"]["costs_by_currency"]["USD"]), Decimal("3"))
        self.assertIsNone(data["budget"])
        self.assertNotIn("private prompt", response.text)

    async def test_owner_sees_budget_reservation_and_adjustments(self):
        async with self.sessions() as db:
            account = GatewayBudgetAccount(
                id=uuid.uuid4(), owner_id=self.owner, currency="USD",
                budget_date=datetime.now(UTC).date(), limit_amount=Decimal("10"),
                spent_amount=Decimal("3"), reserved_amount=Decimal("0"),
            )
            db.add(account)
            await db.flush()
            reservation = GatewayBudgetReservation(
                id=uuid.uuid4(), run_id=self.run_id, account_id=account.id,
                reserved_amount=Decimal("7"), status="settled",
                confirmed_cost=Decimal("3"),
            )
            db.add(reservation)
            await db.flush()
            db.add(GatewayBudgetAdjustment(
                id=uuid.uuid4(), reservation_id=reservation.id,
                previous_cost=Decimal("0"), confirmed_cost=Decimal("3"),
                delta=Decimal("3"),
            ))
            await db.commit()
        data = (await self.get_diagnostics()).json()["data"]["budget"]
        self.assertEqual((data["status"], data["reserved_amount"],
                          data["confirmed_cost"]), ("settled", "7.000000000000", "3.000000000000"))
        self.assertEqual(data["account"]["spent"], "3.000000000000")
        self.assertEqual(data["adjustments"][0]["delta"], "3.000000000000")
        self.assertNotIn(str(self.other), str(data))

    async def test_other_user_and_missing_request_are_hidden(self):
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": str(self.other)}
        self.assertEqual((await self.get_diagnostics()).status_code, 404)
        self.app.dependency_overrides[get_current_user] = lambda: {"user_id": str(self.owner)}
        self.request_id = uuid.uuid4()
        self.assertEqual((await self.get_diagnostics()).status_code, 404)

    async def test_missing_bearer_is_rejected(self):
        self.app.dependency_overrides.pop(get_current_user)
        self.assertEqual((await self.get_diagnostics()).status_code, 401)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test",
        ) as client:
            self.assertEqual((await client.get("/api/runs/recent")).status_code, 401)

    async def test_recent_runs_list_only_owned_visible_sessions(self):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test",
        ) as client:
            response = await client.get("/api/runs/recent")
            self.assertEqual(response.status_code, 200)
            items = response.json()["data"]["items"]
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["request_id"], str(self.request_id))
            self.app.dependency_overrides[get_current_user] = lambda: {"user_id": str(self.other)}
            self.assertEqual((await client.get("/api/runs/recent")).json()["data"]["items"], [])
            self.assertEqual((await client.get("/api/runs/recent?limit=0")).status_code, 422)

    async def test_deleted_session_is_hidden(self):
        async with self.sessions() as db:
            session = await db.get(ChatSession, self.session_id)
            session.deleted_at = datetime.now(UTC)
            await db.commit()
        self.assertEqual((await self.get_diagnostics()).status_code, 404)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test",
        ) as client:
            self.assertEqual((await client.get("/api/runs/recent")).json()["data"]["items"], [])
