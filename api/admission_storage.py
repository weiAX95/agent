"""跨 Redis 切换时，用共享数据库约束同一用户的所有聊天和草稿 Run。"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import DateTime, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from api.models import AgentRun, GatewayRunAdmission, User
from api.redis_admission import WINDOW_MS, AdmissionDenied, AdmissionUnavailable
from src.agent.run_policy import RunStatus


async def _lock_owner(db: AsyncSession, owner_id: uuid.UUID) -> None:
    """按用户串行，不按会话、预算日期或币种分割额度。"""
    if db.get_bind().dialect.name == "postgresql":
        # FOR NO KEY UPDATE 不阻塞其他事务对用户外键的正常引用。
        # 等锁结束后的查询必须能看见前一个 Worker 刚提交的准入记录。
        isolation = await db.scalar(
            select(func.current_setting("transaction_isolation"))
            .select_from(User).where(User.id == owner_id).with_for_update(key_share=True)
        )
        if isolation != "read committed":
            raise AdmissionUnavailable(AdmissionUnavailable.code)
    elif db.get_bind().dialect.name != "sqlite":
        raise AdmissionUnavailable(AdmissionUnavailable.code)


async def record_admission(
    db: AsyncSession, run_id: uuid.UUID, owner_id: uuid.UUID,
    rpm_limit: int, concurrent_limit: int, lease_ms: int, *, reused: bool,
) -> GatewayRunAdmission:
    """调用方在同一事务中提交准入和预算。拒绝超限时不写入准入记录。"""
    await _lock_owner(db, owner_id)
    row = (await db.execute(
        select(AgentRun.status, AgentRun.recovery_required, GatewayRunAdmission)
        .outerjoin(GatewayRunAdmission, GatewayRunAdmission.run_id == AgentRun.id)
        .where(AgentRun.id == run_id, AgentRun.owner_id == owner_id)
        .with_for_update(of=AgentRun)
    )).one_or_none()
    if row is None:
        raise ValueError("Run 不存在或不属于当前用户")
    status, recovery_required, existing = row
    if recovery_required or status not in (RunStatus.CREATED, RunStatus.RUNNING):
        raise AdmissionDenied("GATEWAY_RUN_ALREADY_ADMITTED")

    # PostgreSQL 的 now() 固定在事务开始时。等待用户锁与 Run 锁后再读实际时钟。
    if db.get_bind().dialect.name == "postgresql":
        now = await db.scalar(select(func.clock_timestamp(type_=DateTime(timezone=True))))
    else:
        now = datetime.now(UTC)  # SQLite 仅供离线测试使用
    if existing is not None:
        # 同库且仍持有原租约才允许幂等重试。切空库不能给旧 Run 重新签发租约。
        until = existing.lease_until
        if until is not None and until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if not reused or until is None or until <= now:
            raise AdmissionDenied("GATEWAY_RUN_ALREADY_ADMITTED")
        return existing

    recent = select(GatewayRunAdmission.run_id).where(
        GatewayRunAdmission.owner_id == owner_id,
        GatewayRunAdmission.admitted_at > now - timedelta(milliseconds=WINDOW_MS),
    )
    # 预算可能尚未结清，但已终态的 Run 不占并发。待核对的非终态保留到租约到期。
    active = select(GatewayRunAdmission.run_id).join(
        AgentRun, AgentRun.id == GatewayRunAdmission.run_id,
    ).where(
        GatewayRunAdmission.owner_id == owner_id,
        GatewayRunAdmission.lease_until > now,
        AgentRun.status.in_((RunStatus.CREATED, RunStatus.RUNNING)),
    )
    # 只探测是否已到上限，避免每次都扫描整个历史窗口。
    rpm_full, concurrent_full = (await db.execute(select(
        recent.offset(rpm_limit - 1).exists(),
        active.offset(concurrent_limit - 1).exists(),
    ))).one()
    if rpm_full:
        raise AdmissionDenied("GATEWAY_RPM_EXCEEDED")
    if concurrent_full:
        raise AdmissionDenied("GATEWAY_CONCURRENCY_EXCEEDED")

    entry = GatewayRunAdmission(
        run_id=run_id, owner_id=owner_id, admitted_at=now,
        lease_until=now + timedelta(milliseconds=lease_ms),
    )
    db.add(entry)
    return entry
