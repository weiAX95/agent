import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger, Boolean, CheckConstraint, Date, DateTime, ForeignKey,
    Index, Integer, JSON, Numeric, String, Text, UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from api.base import Base


def gen_uuid():
    return uuid.uuid4()


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=gen_uuid
    )
    username: Mapped[str] = mapped_column(
        String, unique=True, nullable=False, index=True
    )
    email: Mapped[str | None] = mapped_column(String, unique=True)
    hashed_password: Mapped[str] = mapped_column(String, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    __table_args__ = (
        UniqueConstraint("checkpoint_thread_id", name="uq_chat_sessions_thread"),
        UniqueConstraint("owner_id", "legacy_session_id", name="uq_chat_sessions_legacy"),
        CheckConstraint("next_message_seq >= 1", name="ck_chat_sessions_seq"),
        CheckConstraint("length(trim(title)) > 0", name="ck_chat_sessions_title"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False, server_default="新会话")
    checkpoint_thread_id: Mapped[str] = mapped_column(Text, nullable=False)
    legacy_session_id: Mapped[str | None] = mapped_column(Text)
    next_message_seq: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default="1")
    last_message_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index(
    "ix_chat_sessions_owner_activity", ChatSession.owner_id,
    ChatSession.last_message_at.desc(), ChatSession.id.desc(),
    postgresql_where=text("deleted_at IS NULL AND last_message_at IS NOT NULL"),
)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (
        UniqueConstraint("session_id", "seq", name="uq_chat_messages_seq"),
        UniqueConstraint("session_id", "request_id", "role", name="uq_chat_messages_request_role"),
        CheckConstraint("seq >= 1", name="ck_chat_messages_seq"),
        CheckConstraint("role IN ('user', 'assistant')", name="ck_chat_messages_role"),
        CheckConstraint("status IN ('streaming','completed','stopped','failed','interrupted')", name="ck_chat_messages_status"),
        CheckConstraint("role <> 'user' OR status = 'completed'", name="ck_chat_messages_user_status"),
        CheckConstraint(
            "(status = 'streaming' AND finished_at IS NULL) OR "
            "(status <> 'streaming' AND finished_at IS NOT NULL)",
            name="ck_chat_messages_finished",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    session_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("chat_sessions.id", ondelete="RESTRICT"), nullable=False)
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    seq: Mapped[int] = mapped_column(BigInteger, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    model_profile: Mapped[str] = mapped_column(String(32), nullable=False, server_default="default")
    content: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    memory_status: Mapped[str | None] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatStreamEvent(Base):
    """按助手消息归档传输顺序，与业务步骤的 sequence 分离。"""

    __tablename__ = "chat_stream_events"
    __table_args__ = (
        CheckConstraint("(sequence = 0 AND kind = 'scope') OR "
                        "(sequence > 0 AND kind IN ('token', 'agent_step', 'usage'))",
                        name="ck_chat_stream_event_kind"),
        Index("ix_chat_stream_events_expiry", "created_at", "message_id",
              postgresql_where=text("sequence = 0")),
    )
    message_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("chat_messages.id", ondelete="CASCADE"), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ChatRunEvent(Base):
    __tablename__ = "chat_run_events"
    __table_args__ = (
        UniqueConstraint("message_id", "sequence", name="uq_chat_run_events_order"),
        CheckConstraint("sequence >= 1", name="ck_chat_run_events_sequence"),
        CheckConstraint("stage IN ('research','answer','memory')", name="ck_chat_run_events_stage"),
        CheckConstraint("status IN ('started','completed','failed','stopped','skipped')", name="ck_chat_run_events_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("chat_messages.id", ondelete="CASCADE"), nullable=False)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    stage: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    summary: Mapped[str] = mapped_column(String(240), nullable=False)
    sources: Mapped[list] = mapped_column(JSON().with_variant(JSONB, "postgresql"), nullable=False, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AgentRun(Base):
    """持久化执行事实；聊天 Run 关联消息，草稿 Run 只记录运行与费用。"""

    __tablename__ = "agent_runs"
    __table_args__ = (
        UniqueConstraint("session_id", "request_id", name="uq_agent_runs_request"),
        UniqueConstraint("assistant_message_id", name="uq_agent_runs_assistant"),
        CheckConstraint("run_kind IN ('chat','plan_draft')", name="ck_agent_runs_kind"),
        CheckConstraint(
            "(run_kind = 'chat' AND session_id IS NOT NULL AND assistant_message_id IS NOT NULL) "
            "OR (run_kind = 'plan_draft' AND session_id IS NULL AND assistant_message_id IS NULL)",
            name="ck_agent_runs_kind_refs",
        ),
        CheckConstraint("status IN ('created','running','succeeded','failed','cancelled','timed_out')", name="ck_agent_runs_status"),
        CheckConstraint("max_steps > 0 AND steps >= 0 AND steps <= max_steps", name="ck_agent_runs_steps"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    session_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("chat_sessions.id", ondelete="RESTRICT"))
    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    assistant_message_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("chat_messages.id", ondelete="RESTRICT"))
    run_kind: Mapped[str] = mapped_column(String(24), nullable=False, server_default="chat")
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="created")
    max_steps: Mapped[int] = mapped_column(Integer, nullable=False)
    steps: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    recovery_required: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AgentRunReconciliation(Base):
    """人工裁决的不可重复审计记录；不保存原始聊天或工具输出。"""

    __tablename__ = "agent_run_reconciliations"
    __table_args__ = (
        CheckConstraint("external_effect_status IN ('none','confirmed')",
                        name="ck_run_reconciliation_effect_status"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="RESTRICT"), primary_key=True,
    )
    reviewer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False,
    )
    checkpoint_id: Mapped[str | None] = mapped_column(Text)
    external_effect_status: Mapped[str] = mapped_column(String(16), nullable=False)
    evidence_ref: Mapped[str] = mapped_column(String(2048), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class GatewayRunAdmission(Base):
    """跨 Redis 的准入记录。预算拒绝仍计入请求窗口，但不占并发租约。"""

    __tablename__ = "gateway_run_admissions"
    __table_args__ = (
        CheckConstraint("lease_until IS NULL OR lease_until > admitted_at",
                        name="ck_gateway_admission_lease"),
        Index("ix_gateway_admissions_owner_time", "owner_id", "admitted_at"),
        Index("ix_gateway_admissions_owner_lease", "owner_id", "lease_until"),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("agent_runs.id", ondelete="RESTRICT"), primary_key=True,
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False,
    )
    admitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GatewayPriceVersion(Base):
    """按版本保存模型费率；历史事件始终引用原价目表。"""

    __tablename__ = "gateway_price_versions"
    __table_args__ = (
        CheckConstraint("input_per_million >= 0 AND output_per_million >= 0 AND cached_input_per_million >= 0",
                        name="ck_gateway_price_nonnegative"),
    )

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    input_per_million: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    output_per_million: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    cached_input_per_million: Mapped[Decimal] = mapped_column(Numeric(24, 6), nullable=False)
    effective_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GatewayModelCall(Base):
    """每次物理上游尝试独占一个 call_id；重试必须新建一行。"""

    __tablename__ = "gateway_model_calls"
    __table_args__ = (
        CheckConstraint("status IN ('started','succeeded','failed','cancelled','timed_out','unknown')",
                        name="ck_gateway_call_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="RESTRICT"), nullable=False)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    model: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="started")
    price_version_id: Mapped[str | None] = mapped_column(
        ForeignKey("gateway_price_versions.id", ondelete="RESTRICT"))
    trace_id: Mapped[str | None] = mapped_column(String(128))
    upstream_request_id: Mapped[str | None] = mapped_column(String(128))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class GatewayUsageEvent(Base):
    """只插入的供应商用量回执；缺失用量与费用保持 NULL。"""

    __tablename__ = "gateway_usage_events"
    __table_args__ = (
        UniqueConstraint("call_id", "event_key", name="uq_gateway_usage_receipt"),
        CheckConstraint("status IN ('succeeded','failed','cancelled','timed_out','unknown')",
                        name="ck_gateway_usage_status"),
        CheckConstraint("input_tokens IS NULL OR input_tokens >= 0", name="ck_gateway_input_tokens"),
        CheckConstraint("output_tokens IS NULL OR output_tokens >= 0", name="ck_gateway_output_tokens"),
        CheckConstraint("cached_input_tokens IS NULL OR cached_input_tokens >= 0",
                        name="ck_gateway_cached_tokens"),
        CheckConstraint("input_tokens IS NULL OR cached_input_tokens IS NULL OR cached_input_tokens <= input_tokens",
                        name="ck_gateway_cached_within_input"),
        CheckConstraint("cost IS NULL OR (cost >= 0 AND price_version_id IS NOT NULL)",
                        name="ck_gateway_cost_price"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    call_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("gateway_model_calls.id", ondelete="RESTRICT"), nullable=False)
    event_key: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    cached_input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    price_version_id: Mapped[str | None] = mapped_column(ForeignKey("gateway_price_versions.id", ondelete="RESTRICT"))
    currency: Mapped[str | None] = mapped_column(String(3))
    cost: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    is_estimated: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GatewayCallReconciliation(Base):
    """失联调用的人工核对身份与证据；一个 call_id 只允许裁决一次。"""

    __tablename__ = "gateway_call_reconciliations"

    call_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gateway_model_calls.id", ondelete="RESTRICT"), primary_key=True)
    reviewer_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    evidence_ref: Mapped[str] = mapped_column(String(2048), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now())


class GatewayBudgetAccount(Base):
    """用户按 UTC 日期和币种隔离的预算真相；预留必须锁定本行。"""

    __tablename__ = "gateway_budget_accounts"
    __table_args__ = (
        UniqueConstraint("owner_id", "currency", "budget_date", name="uq_gateway_budget_scope"),
        CheckConstraint("limit_amount > 0 AND spent_amount >= 0 AND reserved_amount >= 0",
                        name="ck_gateway_budget_amounts"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    budget_date: Mapped[date] = mapped_column(Date, nullable=False)
    limit_amount: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)
    spent_amount: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False, server_default="0")
    reserved_amount: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GatewayBudgetReservation(Base):
    """每个 Run 最多一次预算预留；未知上游费用仍保持 reserved。"""

    __tablename__ = "gateway_budget_reservations"
    __table_args__ = (
        CheckConstraint("reserved_amount > 0", name="ck_gateway_reservation_positive"),
        CheckConstraint("status IN ('reserved','settled')", name="ck_gateway_reservation_status"),
        CheckConstraint("(status = 'reserved' AND confirmed_cost IS NULL) OR "
                        "(status = 'settled' AND confirmed_cost >= 0)",
                        name="ck_gateway_reservation_settlement"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="RESTRICT"), nullable=False, unique=True)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("gateway_budget_accounts.id", ondelete="RESTRICT"), nullable=False)
    reserved_amount: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="reserved")
    confirmed_cost: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class GatewayBudgetAdjustment(Base):
    """每次确认或更正费用保留一条不可变的账户变动记录。"""

    __tablename__ = "gateway_budget_adjustments"
    __table_args__ = (
        CheckConstraint("previous_cost >= 0 AND confirmed_cost >= 0",
                        name="ck_gateway_budget_adjustment_costs"),
        CheckConstraint("delta = confirmed_cost - previous_cost",
                        name="ck_gateway_budget_adjustment_delta"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    reservation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("gateway_budget_reservations.id", ondelete="RESTRICT"), nullable=False,
    )
    previous_cost: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)
    confirmed_cost: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)
    delta: Mapped[Decimal] = mapped_column(Numeric(30, 12), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class KnowledgeDocument(Base):
    """Catalog for the shared knowledge base; Milvus stores its active chunks."""

    __tablename__ = "knowledge_documents"
    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="ck_knowledge_documents_size"),
        CheckConstraint("chunk_count > 0", name="ck_knowledge_documents_chunks"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    revision: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    content_type: Mapped[str] = mapped_column(String(100), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False)
    uploaded_by: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


Index(
    "ix_knowledge_documents_created", KnowledgeDocument.created_at.desc(),
    KnowledgeDocument.id.desc(),
    postgresql_where=text("deleted_at IS NULL"),
)


class ChatLog(Base):
    __tablename__ = "chat_logs"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    session_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class ChatFeedback(Base):
    """A user's report of one completed answer; raw chat text stays in ChatLog."""

    __tablename__ = "chat_feedback"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    chat_log_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("chat_logs.id", ondelete="CASCADE"),
        nullable=False, unique=True, index=True,
    )
    user_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class LearningPath(Base):
    __tablename__ = "learning_paths"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=gen_uuid
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String, default="active"
    )  # active | completed | archived
    expected_weeks: Mapped[int | None] = mapped_column(Integer)
    owner_id: Mapped[str | None] = mapped_column(
        String
    )  # 本地单用户先不设外键，以后接auth再改
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    topics: Mapped[list["Topic"]] = relationship(
        back_populates="path", cascade="all, delete-orphan"
    )


class Topic(Base):
    __tablename__ = "topics"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=gen_uuid
    )
    path_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("learning_paths.id", ondelete="CASCADE"),
        nullable=False,
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    order_index: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    path: Mapped["LearningPath"] = relationship(back_populates="topics")
    tasks: Mapped[list["Task"]] = relationship(
        back_populates="topic", cascade="all, delete-orphan"
    )


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=gen_uuid
    )
    topic_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("topics.id", ondelete="CASCADE"), nullable=False
    )
    title: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    deliverable: Mapped[str | None] = mapped_column(String(300))
    done_criteria: Mapped[str | None] = mapped_column(String(300))
    order_index: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    status: Mapped[str] = mapped_column(
        String, default="todo"
    )  # todo | in_progress | done
    priority: Mapped[str] = mapped_column(String, default="medium")
    due_date: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    topic: Mapped["Topic"] = relationship(back_populates="tasks")

    VALID_TRANSITIONS = {
        "todo": {"in_progress"},
        "in_progress": {"done", "todo"},
        "done": {"in_progress"},
    }


class TaskProgressEntry(Base):
    """用户提交的不可变任务进展或成果记录。"""

    __tablename__ = "task_progress_entries"
    __table_args__ = (
        CheckConstraint("kind IN ('progress', 'result')", name="ck_task_progress_entries_kind"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    task_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    owner_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(),
    )


class PlanDraftConfirmation(Base):
    """确认请求的持久凭据；同一用户和确认 ID 永远只对应一条路径。"""

    __tablename__ = "plan_draft_confirmations"
    __table_args__ = (
        UniqueConstraint("owner_id", "confirmation_id", name="uq_plan_draft_confirmations_owner_request"),
        UniqueConstraint("path_id", name="uq_plan_draft_confirmations_path"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    confirmation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    draft_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    path_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("learning_paths.id", ondelete="RESTRICT"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class PlanReviewConfirmation(Base):
    """调整确认的永久回执；重试始终返回首次保存的结果。"""

    __tablename__ = "plan_review_confirmations"
    __table_args__ = (
        UniqueConstraint("owner_id", "confirmation_id", name="uq_plan_review_confirmations_owner_request"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"), nullable=False)
    confirmation_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    path_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("learning_paths.id", ondelete="RESTRICT"), nullable=False, index=True)
    draft_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    result_snapshot: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

# Register additive knowledge tables with the application's shared metadata.
from api.knowledge_models import KnowledgeAuditEvent, KnowledgeChunkRecord, KnowledgeIndexJob


class ToolApproval(Base):
    """等待用户裁决的独立提案，绝不在运行中的聊天锁里等人。"""

    __tablename__ = "tool_approvals"
    __table_args__ = (
        UniqueConstraint("run_id", "task_id", name="uq_tool_approval_run_task"),
        CheckConstraint("kind IN ('progress','result')", name="ck_tool_approval_kind"),
        CheckConstraint("length(trim(summary)) BETWEEN 1 AND 2000", name="ck_tool_approval_summary"),
        CheckConstraint("expires_at > created_at", name="ck_tool_approval_expiry"),
        CheckConstraint(
            "(status = 'waiting_approval' AND decided_at IS NULL) OR "
            "(status IN ('approved','rejected','expired') AND decided_at IS NOT NULL)",
            name="ck_tool_approval_decision",
        ),
        Index("ix_tool_approval_owner_state", "owner_id", "status", "expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="RESTRICT"))
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    summary: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(24), server_default="waiting_approval")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ToolAuditEvent(Base):
    """每次尝试使用服务端生成的调用 ID 串联起止事件，不保存输入、输出或异常原文。"""

    __tablename__ = "tool_audit_events"
    __table_args__ = (
        UniqueConstraint("call_id", "phase", name="uq_tool_audit_call_phase"),
        CheckConstraint("phase IN ('start','end')", name="ck_tool_audit_phase"),
        CheckConstraint("scope IN ('chat','research','knowledge')", name="ck_tool_audit_scope"),
        CheckConstraint("elapsed_ms >= 0 AND output_bytes >= 0", name="ck_tool_audit_size"),
        Index("ix_tool_audit_run", "run_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=gen_uuid)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("agent_runs.id", ondelete="RESTRICT"))
    call_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    phase: Mapped[str] = mapped_column(String(8))
    scope: Mapped[str] = mapped_column(String(16))
    tool_name: Mapped[str] = mapped_column(String(48))
    outcome: Mapped[str] = mapped_column(String(32))
    elapsed_ms: Mapped[int] = mapped_column(Integer)
    output_bytes: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
