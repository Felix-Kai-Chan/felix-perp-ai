-- AI 旁路服务的持久化结构（幂等，可重复执行）。
-- 与核心业务表隔离，均为 ai_ 前缀，不影响 felix 现有 schema。

-- 会话：一次对话线程
CREATE TABLE IF NOT EXISTS ai_sessions (
    id          BIGSERIAL PRIMARY KEY,
    user_addr   TEXT,
    title       TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 草稿：状态机载体（draft -> pending_confirm -> confirmed -> submitted -> done/failed/cancelled）
CREATE TABLE IF NOT EXISTS ai_drafts (
    id          BIGSERIAL PRIMARY KEY,
    session_id  BIGINT REFERENCES ai_sessions(id) ON DELETE CASCADE,
    user_addr   TEXT NOT NULL,
    action      TEXT NOT NULL,
    params      JSONB NOT NULL,
    say         TEXT,
    status      TEXT NOT NULL DEFAULT 'draft',
    idem_key    TEXT NOT NULL,
    result      JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT ai_drafts_status_chk CHECK (
        status IN ('draft','pending_confirm','confirmed','submitted','done','failed','cancelled')
    ),
    CONSTRAINT ai_drafts_idem_key_uniq UNIQUE (idem_key)
);

-- 审计：条件 -> 建议 -> 执行 -> 结果，全链路可追溯
CREATE TABLE IF NOT EXISTS ai_audit (
    id          BIGSERIAL PRIMARY KEY,
    draft_id    BIGINT REFERENCES ai_drafts(id) ON DELETE SET NULL,
    user_addr   TEXT,
    event       TEXT NOT NULL,
    payload     JSONB,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_ai_drafts_session ON ai_drafts(session_id);
CREATE INDEX IF NOT EXISTS idx_ai_drafts_status  ON ai_drafts(status);
CREATE INDEX IF NOT EXISTS idx_ai_audit_draft    ON ai_audit(draft_id);
