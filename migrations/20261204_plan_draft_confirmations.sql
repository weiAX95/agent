-- 先执行 T3 非聊天 Run 迁移，再执行本迁移；已有任务的两个新字段允许为空。
ALTER TABLE public.tasks ADD COLUMN IF NOT EXISTS deliverable varchar(300);
ALTER TABLE public.tasks ADD COLUMN IF NOT EXISTS done_criteria varchar(300);
ALTER TABLE public.tasks ADD COLUMN IF NOT EXISTS order_index integer NOT NULL DEFAULT 0;

CREATE TABLE IF NOT EXISTS public.plan_draft_confirmations (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    confirmation_id uuid NOT NULL,
    draft_digest varchar(64) NOT NULL,
    path_id uuid NOT NULL REFERENCES public.learning_paths(id) ON DELETE RESTRICT,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_plan_draft_confirmations_owner_request UNIQUE (owner_id, confirmation_id),
    CONSTRAINT uq_plan_draft_confirmations_path UNIQUE (path_id)
);
