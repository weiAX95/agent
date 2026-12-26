-- 升级时先停写、隔离所有旧 Worker，再在单一事务执行迁移。
-- 旧版预算拒绝只有 Redis 计数，无法从预留推断。清空或切换 Redis 前须停写满 60 秒。
CREATE TABLE IF NOT EXISTS public.gateway_run_admissions (
    run_id uuid PRIMARY KEY REFERENCES public.agent_runs(id) ON DELETE RESTRICT,
    owner_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    admitted_at timestamptz NOT NULL,
    lease_until timestamptz,
    CONSTRAINT ck_gateway_admission_lease CHECK (
        lease_until IS NULL OR lease_until > admitted_at
    )
);

CREATE INDEX IF NOT EXISTS ix_gateway_admissions_owner_time
    ON public.gateway_run_admissions(owner_id, admitted_at);
CREATE INDEX IF NOT EXISTS ix_gateway_admissions_owner_lease
    ON public.gateway_run_admissions(owner_id, lease_until);

-- 旧版先取得 Redis 租约才开始预算事务。用预留创建时间保守近似准入时间，
-- 最近一分钟内即使已结算也计入 RPM。未终态（含待核对）的原始租约无法还原，
-- 按 RunAdmission.admit 的 3660 秒上界占位，运行结束后由终态判断提前释放。
-- 重跑仅补缺失行，绝不改写新代码已经记录的实际准入时间和租约。
INSERT INTO public.gateway_run_admissions (run_id, owner_id, admitted_at, lease_until)
SELECT r.id, r.owner_id, b.created_at,
       CASE WHEN r.status IN ('created', 'running')
            THEN b.created_at + interval '3660 seconds' END
FROM public.gateway_budget_reservations b
JOIN public.agent_runs r ON r.id = b.run_id
WHERE b.created_at > statement_timestamp() - interval '60 seconds'
   OR (r.status IN ('created', 'running')
       AND b.created_at > statement_timestamp() - interval '3660 seconds')
ON CONFLICT (run_id) DO NOTHING;

-- 回滚时先停写并排空在途执行，核对原 Redis 的限流窗口。旧程序可保留这张表。
