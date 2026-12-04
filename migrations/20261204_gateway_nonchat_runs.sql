-- 模型调用必须归属持久 Run；计划草稿不创建聊天会话或正式学习计划。
-- 先增加带默认值的类型，再放宽仅供非聊天 Run 使用的外键。
ALTER TABLE public.agent_runs
    ADD COLUMN IF NOT EXISTS run_kind varchar(24) NOT NULL DEFAULT 'chat';

ALTER TABLE public.agent_runs
    ALTER COLUMN session_id DROP NOT NULL,
    ALTER COLUMN assistant_message_id DROP NOT NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_agent_runs_kind') THEN
        ALTER TABLE public.agent_runs ADD CONSTRAINT ck_agent_runs_kind
            CHECK (run_kind IN ('chat', 'plan_draft'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_agent_runs_kind_refs') THEN
        ALTER TABLE public.agent_runs ADD CONSTRAINT ck_agent_runs_kind_refs
            CHECK (
                (run_kind = 'chat' AND session_id IS NOT NULL AND assistant_message_id IS NOT NULL)
                OR (run_kind = 'plan_draft' AND session_id IS NULL AND assistant_message_id IS NULL)
            );
    END IF;
END $$;

-- 回滚前须先停用草稿入口并处理已有 plan_draft Run；不可直接恢复 NOT NULL。
