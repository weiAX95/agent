-- 先应用 task_progress_entries 迁移；再新增调整确认的永久幂等回执。
CREATE TABLE IF NOT EXISTS public.plan_review_confirmations (
    id uuid PRIMARY KEY,
    owner_id uuid NOT NULL REFERENCES public.users(id) ON DELETE RESTRICT,
    confirmation_id uuid NOT NULL,
    path_id uuid NOT NULL REFERENCES public.learning_paths(id) ON DELETE RESTRICT,
    draft_digest varchar(64) NOT NULL,
    result_snapshot jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_plan_review_confirmations_owner_request UNIQUE (owner_id, confirmation_id)
);

CREATE INDEX IF NOT EXISTS ix_plan_review_confirmations_path_id
    ON public.plan_review_confirmations (path_id);
