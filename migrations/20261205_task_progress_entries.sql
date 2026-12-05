-- 任务进展和成果是用户提交的不可变记录；先迁移，再部署 T6 API。
CREATE TABLE IF NOT EXISTS public.task_progress_entries (
    id uuid PRIMARY KEY,
    task_id uuid NOT NULL REFERENCES public.tasks(id) ON DELETE CASCADE,
    owner_id varchar NOT NULL,
    kind varchar(16) NOT NULL,
    summary text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT ck_task_progress_entries_kind CHECK (kind IN ('progress', 'result'))
);

CREATE INDEX IF NOT EXISTS ix_task_progress_entries_task_id
    ON public.task_progress_entries (task_id);
CREATE INDEX IF NOT EXISTS ix_task_progress_entries_owner_id
    ON public.task_progress_entries (owner_id);
