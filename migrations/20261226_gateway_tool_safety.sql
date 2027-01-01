-- 在同一事务内迁移。审批与聊天执行解耦，提案超时后不再允许提交。
CREATE TABLE IF NOT EXISTS public.tool_approvals (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    run_id uuid NOT NULL REFERENCES public.agent_runs(id) ON DELETE RESTRICT,
    task_id uuid NOT NULL REFERENCES public.tasks(id) ON DELETE CASCADE,
    kind varchar(16) NOT NULL,
    summary text NOT NULL,
    status varchar(24) NOT NULL DEFAULT 'waiting_approval',
    created_at timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL,
    decided_at timestamptz,
    CONSTRAINT uq_tool_approval_run_task UNIQUE (run_id, task_id),
    CONSTRAINT ck_tool_approval_kind CHECK (kind IN ('progress','result')),
    CONSTRAINT ck_tool_approval_summary CHECK (length(trim(summary)) BETWEEN 1 AND 2000),
    CONSTRAINT ck_tool_approval_expiry CHECK (expires_at > created_at),
    CONSTRAINT ck_tool_approval_decision CHECK (
        (status = 'waiting_approval' AND decided_at IS NULL) OR
        (status IN ('approved','rejected','expired') AND decided_at IS NOT NULL)
    )
);
CREATE INDEX IF NOT EXISTS ix_tool_approval_owner_state
    ON public.tool_approvals(owner_id, status, expires_at);

-- 请求参数、网页、用户消息、审批内容和异常文本均不进入工具审计。
CREATE TABLE IF NOT EXISTS public.tool_audit_events (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    run_id uuid NOT NULL REFERENCES public.agent_runs(id) ON DELETE RESTRICT,
    call_id uuid NOT NULL,
    phase varchar(8) NOT NULL,
    scope varchar(16) NOT NULL,
    tool_name varchar(48) NOT NULL,
    outcome varchar(32) NOT NULL,
    elapsed_ms integer NOT NULL,
    output_bytes integer NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_tool_audit_call_phase UNIQUE (call_id, phase),
    CONSTRAINT ck_tool_audit_phase CHECK (phase IN ('start','end')),
    CONSTRAINT ck_tool_audit_scope CHECK (scope IN ('chat','research','knowledge')),
    CONSTRAINT ck_tool_audit_size CHECK (elapsed_ms >= 0 AND output_bytes >= 0)
);
CREATE INDEX IF NOT EXISTS ix_tool_audit_run ON public.tool_audit_events(run_id, created_at);

CREATE OR REPLACE FUNCTION public.reject_tool_audit_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'tool audit events are append-only';
END;
$$;
DROP TRIGGER IF EXISTS tool_audit_append_only ON public.tool_audit_events;
CREATE TRIGGER tool_audit_append_only BEFORE UPDATE OR DELETE ON public.tool_audit_events
    FOR EACH ROW EXECUTE FUNCTION public.reject_tool_audit_change();

-- 裁决只允许变更一次，不得在审批时替换任务、正文、身份或过期时间。
CREATE OR REPLACE FUNCTION public.guard_tool_decision() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status <> 'waiting_approval' OR NEW.status = 'waiting_approval'
       OR (to_jsonb(OLD) - 'status' - 'decided_at') IS DISTINCT FROM
          (to_jsonb(NEW) - 'status' - 'decided_at') THEN
        RAISE EXCEPTION 'invalid tool approval transition';
    END IF;
    RETURN NEW;
END;
$$;
DROP TRIGGER IF EXISTS tool_decision_once ON public.tool_approvals;
CREATE TRIGGER tool_decision_once BEFORE UPDATE ON public.tool_approvals
    FOR EACH ROW EXECUTE FUNCTION public.guard_tool_decision();
-- 回滚时先关闭审批入口，待未决提案到期。旧代码可忽略这两张表，保留裁决和审计。
