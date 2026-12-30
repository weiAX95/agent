"""Authenticated, read-only inspection of one chat request's gateway execution."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from api.auth import get_current_user
from api.chat_storage import owned_session
from api.db import get_db
from api.models import (
    AgentRun, ChatMessage, ChatRunEvent, ChatSession, GatewayBudgetAccount,
    GatewayBudgetAdjustment, GatewayBudgetReservation, GatewayModelCall,
    GatewayUsageEvent, ToolAuditEvent,
)
from api.routers.sessions import owner_id
from api.usage_storage import summarize_run_usage

router = APIRouter(prefix="/api/sessions", tags=["gateway-observability"])
recent_router = APIRouter(prefix="/api/runs", tags=["gateway-observability"])


def _iso(value):
    return value.isoformat() if value is not None else None


@recent_router.get("/recent")
async def recent_runs(
    limit: int = Query(default=20, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """只列当前用户仍可访问的会话，供诊断时找到 session_id 与 request_id。"""
    owner = owner_id(current_user)
    runs = (await db.scalars(select(AgentRun).join(
        ChatSession, ChatSession.id == AgentRun.session_id,
    ).where(
        AgentRun.owner_id == owner,
        ChatSession.owner_id == owner,
        ChatSession.deleted_at.is_(None),
    ).order_by(AgentRun.created_at.desc(), AgentRun.id.desc()).limit(limit))).all()
    return {"code": 0, "data": {"items": [{
        "run_id": str(run.id), "session_id": str(run.session_id),
        "request_id": str(run.request_id), "status": run.status,
        "recovery_required": run.recovery_required,
        "created_at": _iso(run.created_at), "finished_at": _iso(run.finished_at),
    } for run in runs]}, "message": "ok"}


@recent_router.get("/{run_id}/metrics")
async def run_metrics(
    run_id: uuid.UUID,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """按用户读取聊天或草稿 Run 的计量，不包含调用正文与连接配置。"""
    owner = owner_id(current_user)
    run = await db.scalar(select(AgentRun).where(
        AgentRun.id == run_id, AgentRun.owner_id == owner,
    ))
    if run is None:
        raise HTTPException(404, "运行不存在")
    calls = (await db.scalars(select(GatewayModelCall).where(
        GatewayModelCall.run_id == run_id, GatewayModelCall.owner_id == owner,
    ))).all()
    receipts = (await db.scalars(select(GatewayUsageEvent).where(
        GatewayUsageEvent.call_id.in_([call.id for call in calls]),
    ))).all() if calls else []
    costs, _selected_costs = summarize_run_usage(calls, receipts)
    # 用量与费率独立：无价格的供应商回执仍能证明 token；传输/人工估算不算供应商 usage。
    selected_usage = {}
    for receipt in sorted(receipts, key=lambda row: (row.created_at, row.id), reverse=True):
        if receipt.source == "provider" and not receipt.is_estimated:
            selected_usage.setdefault(receipt.call_id, receipt)
    known_input = sum(row.input_tokens for row in selected_usage.values()
                      if row.input_tokens is not None)
    known_output = sum(row.output_tokens for row in selected_usage.values()
                       if row.output_tokens is not None)
    usage_known = sum(row.input_tokens is not None and row.output_tokens is not None
                      for row in selected_usage.values())
    all_usage_known = usage_known == len(calls)
    return {"code": 0, "data": {
        "run_id": str(run.id), "run_kind": run.run_kind, "status": run.status,
        "call_count": len(calls), "usage_known_call_count": usage_known,
        "unknown_usage_call_count": len(calls) - usage_known,
        "known_input_tokens": known_input, "known_output_tokens": known_output,
        "input_tokens": known_input if all_usage_known else None,
        "output_tokens": known_output if all_usage_known else None,
        "costs_by_currency": {currency: str(cost) for currency, cost
                              in sorted(costs.costs_by_currency.items())},
        "priced_call_count": costs.priced_call_count,
        "unknown_cost_call_count": costs.unknown_cost_call_count,
        "models": sorted({call.model for call in calls}),
        "price_version_ids": sorted({call.price_version_id for call in calls
                                      if call.price_version_id is not None}),
    }, "message": "ok"}


@router.get("/{session_id}/requests/{request_id}/diagnostics")
async def request_diagnostics(
    session_id: uuid.UUID,
    request_id: uuid.UUID,
    current_user: dict = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """按会话归属读取 Run、步骤和物理调用；不返回提示词、回复或审计证据。"""
    owner = owner_id(current_user)
    await owned_session(db, owner, session_id)
    run = await db.scalar(select(AgentRun).where(
        AgentRun.owner_id == owner,
        AgentRun.session_id == session_id,
        AgentRun.request_id == request_id,
    ))
    if run is None:
        raise HTTPException(404, "请求不存在")

    message = await db.get(ChatMessage, run.assistant_message_id)
    tools = (await db.scalars(select(ToolAuditEvent).where(
        ToolAuditEvent.owner_id == owner, ToolAuditEvent.run_id == run.id,
    ).order_by(ToolAuditEvent.created_at, ToolAuditEvent.id))).all()
    steps = (await db.scalars(select(ChatRunEvent).where(
        ChatRunEvent.message_id == run.assistant_message_id,
    ).order_by(ChatRunEvent.sequence))).all()
    calls = (await db.scalars(select(GatewayModelCall).where(
        GatewayModelCall.run_id == run.id,
        GatewayModelCall.owner_id == owner,
    ).order_by(GatewayModelCall.started_at, GatewayModelCall.id))).all()
    receipts = (await db.scalars(select(GatewayUsageEvent).where(
        GatewayUsageEvent.call_id.in_([call.id for call in calls]),
    ).order_by(GatewayUsageEvent.created_at, GatewayUsageEvent.id))).all() if calls else []
    receipts_by_call = {call.id: [] for call in calls}
    for receipt in receipts:
        receipts_by_call[receipt.call_id].append(receipt)
    summary, selected_by_call = summarize_run_usage(calls, receipts)

    budget_data = None
    # M4 迁移尚未执行的旧部署仍可使用原有诊断接口。
    budget_schema_exists = (db.get_bind().dialect.name != "postgresql" or bool(
        await db.scalar(text("SELECT to_regclass('public.gateway_budget_reservations')"))
    ))
    if budget_schema_exists:
        reservation = await db.scalar(select(GatewayBudgetReservation).where(
            GatewayBudgetReservation.run_id == run.id,
        ))
        if reservation is not None:
            account = await db.scalar(select(GatewayBudgetAccount).where(
                GatewayBudgetAccount.id == reservation.account_id,
                GatewayBudgetAccount.owner_id == owner,
            ))
            if account is None:
                raise RuntimeError("预算预留引用的账户不存在或归属错误")
            adjustments = (await db.scalars(select(GatewayBudgetAdjustment).where(
                GatewayBudgetAdjustment.reservation_id == reservation.id,
            ).order_by(GatewayBudgetAdjustment.created_at, GatewayBudgetAdjustment.id))).all()
            # 金额用字符串返回，避免 JSON 浮点误差；不暴露其他用户的账户或调用正文。
            budget_data = {
                "status": reservation.status,
                "reserved_amount": str(reservation.reserved_amount),
                "confirmed_cost": (str(reservation.confirmed_cost)
                                   if reservation.confirmed_cost is not None else None),
                "currency": account.currency,
                "budget_date": account.budget_date.isoformat(),
                "account": {
                    "limit": str(account.limit_amount),
                    "spent": str(account.spent_amount),
                    "reserved": str(account.reserved_amount),
                },
                "adjustments": [{
                    "previous_cost": str(row.previous_cost),
                    "confirmed_cost": str(row.confirmed_cost),
                    "delta": str(row.delta),
                    "created_at": _iso(row.created_at),
                } for row in adjustments],
            }

    call_data = []
    for call in calls:
        events = receipts_by_call[call.id]
        # 汇总与明细共享被选中的确认回执；未知费用不能显示为零。
        selected = selected_by_call.get(call.id)
        duration_ms = (int((call.finished_at - call.started_at).total_seconds() * 1000)
                       if call.finished_at is not None else None)
        call_data.append({
            "call_id": str(call.id), "provider": call.provider, "model": call.model,
            "status": call.status, "trace_id": call.trace_id,
            "upstream_request_id": call.upstream_request_id,
            "started_at": _iso(call.started_at), "finished_at": _iso(call.finished_at),
            "duration_ms": duration_ms, "price_version_id": call.price_version_id,
            "selected_cost_event_id": str(selected.id) if selected else None,
            "usage_events": [{
                "event_id": str(event.id), "status": event.status, "source": event.source,
                "input_tokens": event.input_tokens, "output_tokens": event.output_tokens,
                "cached_input_tokens": event.cached_input_tokens,
                "cost": str(event.cost) if event.cost is not None else None,
                "currency": event.currency, "is_estimated": event.is_estimated,
                "created_at": _iso(event.created_at),
            } for event in events],
        })

    return {"code": 0, "data": {
        "tool_events": [{
            "call_id": str(event.call_id), "tool_name": event.tool_name, "scope": event.scope,
            "phase": event.phase, "outcome": event.outcome, "elapsed_ms": event.elapsed_ms,
            "output_bytes": event.output_bytes, "created_at": _iso(event.created_at),
        } for event in tools],
        "run": {
            "run_id": str(run.id), "session_id": str(run.session_id),
            "request_id": str(run.request_id), "status": run.status,
            "recovery_required": run.recovery_required,
            "steps": run.steps, "max_steps": run.max_steps,
            "created_at": _iso(run.created_at), "finished_at": _iso(run.finished_at),
            "deadline_at": _iso(run.deadline_at),
            "message_status": message.status if message else None,
            "error_code": message.error_code if message else None,
            "model_profile": message.model_profile if message else None,
        },
        "steps": [{
            "sequence": step.sequence, "stage": step.stage, "status": step.status,
            "summary": step.summary, "created_at": _iso(step.created_at),
        } for step in steps],
        "calls": call_data,
        "budget": budget_data,
        "summary": {
            "call_count": summary.call_count,
            "priced_call_count": summary.priced_call_count,
            "unknown_cost_call_count": summary.unknown_cost_call_count,
            "costs_by_currency": {currency: str(cost) for currency, cost
                                  in summary.costs_by_currency.items()},
        },
    }, "message": "ok"}
