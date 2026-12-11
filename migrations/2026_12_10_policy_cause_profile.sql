-- 政策语义画像表（v1.10.0-alpha.3）
-- 说明：按政策版本存储大模型生成的"能解决哪些致贫原因"画像，供规则 1 使用。
CREATE TABLE IF NOT EXISTS policy_cause_profile (
    profile_id VARCHAR(64) PRIMARY KEY,
    policy_version_id VARCHAR(64) NOT NULL REFERENCES policy_measure_version(version_id) ON DELETE CASCADE,
    causes JSONB NOT NULL DEFAULT '[]'::jsonb,
    problem_solved TEXT NOT NULL DEFAULT '',
    effect VARCHAR(32) NOT NULL DEFAULT 'SERVICE',
    audience_hint JSONB NOT NULL DEFAULT '[]'::jsonb,
    evidence_quote TEXT NOT NULL DEFAULT '',
    confidence VARCHAR(16) NOT NULL DEFAULT 'LOW',
    model_name VARCHAR(128) NOT NULL DEFAULT '',
    profile_revision INTEGER NOT NULL DEFAULT 1,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_cause_profile_version ON policy_cause_profile(policy_version_id);
CREATE INDEX IF NOT EXISTS idx_cause_profile_rev ON policy_cause_profile(profile_revision);
CREATE UNIQUE INDEX IF NOT EXISTS uq_cause_profile_version_rev
    ON policy_cause_profile(policy_version_id, profile_revision);
