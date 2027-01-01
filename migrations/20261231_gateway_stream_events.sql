-- 续传会比对原档位。以前仅在 API 启动时补列，独立的新库初始化也需要这列。
ALTER TABLE public.chat_messages ADD COLUMN IF NOT EXISTS
    model_profile VARCHAR(32) NOT NULL DEFAULT 'default';

-- 只保存已经过输出保护的增量事件。终态由 chat_messages 生成，不再复制整段回答。
CREATE TABLE IF NOT EXISTS public.chat_stream_events (
    message_id UUID NOT NULL REFERENCES public.chat_messages(id) ON DELETE CASCADE,
    sequence INTEGER NOT NULL,
    kind VARCHAR(16) NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (message_id, sequence),
    CONSTRAINT ck_chat_stream_event_kind CHECK (
        (sequence = 0 AND kind = 'scope') OR
        (sequence > 0 AND kind IN ('token', 'agent_step', 'usage'))
    )
);
CREATE INDEX IF NOT EXISTS ix_chat_stream_events_expiry
    ON public.chat_stream_events (created_at, message_id) WHERE sequence = 0;
