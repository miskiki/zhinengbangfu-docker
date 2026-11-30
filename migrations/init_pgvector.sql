-- 江西省智能帮扶系统 PostgreSQL + pgvector 初始化迁移脚本 V1.0
CREATE EXTENSION IF NOT EXISTS vector;

-- 1. 行政区划树
CREATE TABLE IF NOT EXISTS administrative_region (
    code VARCHAR(32) PRIMARY KEY,
    name VARCHAR(128) NOT NULL,
    parent_code VARCHAR(32),
    level VARCHAR(32) NOT NULL, -- PROVINCE / CITY / COUNTY / TOWN / VILLAGE
    valid_from DATE,
    valid_to DATE
);
CREATE INDEX IF NOT EXISTS idx_admin_region_name ON administrative_region(name);

-- 2. 政策原件表 (policy_file)
CREATE TABLE IF NOT EXISTS policy_file (
    file_id VARCHAR(64) PRIMARY KEY,
    sha256 VARCHAR(64) NOT NULL,
    name VARCHAR(512) NOT NULL,
    mime VARCHAR(128) NOT NULL,
    object_key VARCHAR(1024) NOT NULL,
    size BIGINT NOT NULL,
    uploaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    preview_key VARCHAR(1024),
    file_role VARCHAR(32) NOT NULL DEFAULT 'PRIMARY', -- PRIMARY (主表/主文件) / ATTACHMENT (补充公文原件)
    schema_analysis_json JSONB -- 记录自动识别出的有效业务字段与排除的无用字段
);
CREATE INDEX IF NOT EXISTS idx_policy_file_sha256 ON policy_file(sha256);

-- 3. 正式政策文件元数据 (policy_document)
CREATE TABLE IF NOT EXISTS policy_document (
    document_id VARCHAR(64) PRIMARY KEY,
    file_id VARCHAR(64) REFERENCES policy_file(file_id) ON DELETE RESTRICT,
    title VARCHAR(512) NOT NULL,
    doc_no VARCHAR(256),
    issuer VARCHAR(256),
    issue_region VARCHAR(128),
    issued_on VARCHAR(64),
    doc_type VARCHAR(64),
    verification VARCHAR(64) NOT NULL DEFAULT 'PENDING',
    attachment_file_id VARCHAR(64) REFERENCES policy_file(file_id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_policy_doc_title ON policy_document(title);

-- 4. 具体可推荐帮扶措施 (policy_measure)
CREATE TABLE IF NOT EXISTS policy_measure (
    measure_id VARCHAR(64) PRIMARY KEY,
    canonical_name VARCHAR(512) NOT NULL,
    category_1 VARCHAR(128) NOT NULL,
    category_2 VARCHAR(128),
    category_3 VARCHAR(128),
    measure_kind VARCHAR(32) NOT NULL DEFAULT 'MEASURE', -- MEASURE / SERVICE
    policy_attribute VARCHAR(64) NOT NULL DEFAULT '普惠性政策',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_policy_measure_cat1 ON policy_measure(category_1);

-- 5. 政策措施版本 (policy_measure_version)
CREATE TABLE IF NOT EXISTS policy_measure_version (
    version_id VARCHAR(64) PRIMARY KEY,
    measure_id VARCHAR(64) NOT NULL REFERENCES policy_measure(measure_id) ON DELETE CASCADE,
    applicable_regions JSONB NOT NULL DEFAULT '[]'::jsonb,
    region_text VARCHAR(512),
    year VARCHAR(32),
    valid_from VARCHAR(64),
    valid_to VARCHAR(64),
    target_groups_text TEXT,
    conditions_text TEXT,
    content_text TEXT,
    support_method VARCHAR(128),
    benefit_category VARCHAR(128),
    amount_spec JSONB,
    workflow_spec JSONB,
    dimension_tags JSONB NOT NULL DEFAULT '{}'::jsonb, -- 劳动能力/健康状况/年龄/致贫类型等业务维度
    status VARCHAR(32) NOT NULL DEFAULT 'PUBLISHED', -- DRAFT / AWAITING_REVIEW / PUBLISHED / DISABLED
    catalog_revision INTEGER NOT NULL DEFAULT 1,
    keyword_terms TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_pmv_measure_id ON policy_measure_version(measure_id);
CREATE INDEX IF NOT EXISTS idx_pmv_status ON policy_measure_version(status);

-- 6. 原文位置引用 (policy_source_ref)
CREATE TABLE IF NOT EXISTS policy_source_ref (
    source_ref_id VARCHAR(64) PRIMARY KEY,
    file_id VARCHAR(64) NOT NULL REFERENCES policy_file(file_id) ON DELETE CASCADE,
    locator_json JSONB NOT NULL, -- {sheet, row_number, cell_range, page, paragraph}
    natural_summary TEXT NOT NULL, -- 自然语言总结展示
    business_fields_json JSONB NOT NULL DEFAULT '{}'::jsonb, -- 识别出的有效业务字段键值对
    raw_all_fields_json JSONB NOT NULL DEFAULT '{}'::jsonb, -- 原始全部39列或异构列详情
    ignored_fields_json JSONB NOT NULL DEFAULT '[]'::jsonb, -- 自动排除的非业务辅助列
    quote_hash VARCHAR(64),
    extraction_method VARCHAR(64) NOT NULL DEFAULT 'STRUCTURED_EXCEL'
);

-- 7. 措施与原文多对多关联 (policy_measure_source)
CREATE TABLE IF NOT EXISTS policy_measure_source (
    id SERIAL PRIMARY KEY,
    version_id VARCHAR(64) NOT NULL REFERENCES policy_measure_version(version_id) ON DELETE CASCADE,
    document_id VARCHAR(64) REFERENCES policy_document(document_id) ON DELETE SET NULL,
    source_ref_id VARCHAR(64) NOT NULL REFERENCES policy_source_ref(source_ref_id) ON DELETE CASCADE,
    relation_kind VARCHAR(64) NOT NULL DEFAULT 'PRIMARY_CLAUSE'
);

-- 8. 正式资格规则版本 (policy_rule_version)
CREATE TABLE IF NOT EXISTS policy_rule_version (
    rule_version_id VARCHAR(64) PRIMARY KEY,
    version_id VARCHAR(64) NOT NULL REFERENCES policy_measure_version(version_id) ON DELETE CASCADE,
    rule_json JSONB NOT NULL,
    schema_version VARCHAR(32) NOT NULL DEFAULT '1.0',
    approved_by VARCHAR(128),
    approved_at TIMESTAMPTZ,
    review_note TEXT,
    status VARCHAR(32) NOT NULL DEFAULT 'PENDING_REVIEW' -- PENDING_REVIEW / APPROVED / ARCHIVED
);
CREATE INDEX IF NOT EXISTS idx_prv_version_id ON policy_rule_version(version_id);

-- 9. 政策间关系表 (policy_relation)
CREATE TABLE IF NOT EXISTS policy_relation (
    relation_id VARCHAR(64) PRIMARY KEY,
    from_id VARCHAR(64) NOT NULL,
    to_id VARCHAR(64) NOT NULL,
    relation_type VARCHAR(64) NOT NULL, -- BASED_ON / IMPLEMENTS / SUPPLEMENTS / AMENDS / REPLACES / REPEALS / CONFLICTS_WITH / LIMITS_COMBINATION
    affected_clause TEXT,
    valid_range VARCHAR(128),
    evidence_ref VARCHAR(64),
    review_status VARCHAR(32) NOT NULL DEFAULT 'APPROVED'
);

-- 10. Embedding 模型版本配置与 Chunks
CREATE TABLE IF NOT EXISTS embedding_profile (
    embedding_profile_version VARCHAR(64) PRIMARY KEY,
    model_id VARCHAR(128) NOT NULL,
    dimensions INTEGER NOT NULL DEFAULT 1024,
    metric VARCHAR(32) NOT NULL DEFAULT 'cosine',
    normalize BOOLEAN NOT NULL DEFAULT TRUE,
    chunk_strategy VARCHAR(64) NOT NULL DEFAULT 'MEASURE_CLAUSE_V1',
    status VARCHAR(32) NOT NULL DEFAULT 'ACTIVE',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS policy_chunk (
    chunk_id VARCHAR(64) PRIMARY KEY,
    version_id VARCHAR(64) NOT NULL REFERENCES policy_measure_version(version_id) ON DELETE CASCADE,
    source_ref_id VARCHAR(64) REFERENCES policy_source_ref(source_ref_id) ON DELETE SET NULL,
    content TEXT NOT NULL,
    keyword_terms TEXT,
    embedding_profile_version VARCHAR(64) NOT NULL,
    embedding_json JSONB -- 兼容通用维度及离线降级特征向量
);
CREATE INDEX IF NOT EXISTS idx_policy_chunk_version ON policy_chunk(version_id);

-- 11. 政策导入任务状态机 (policy_import_job)
CREATE TABLE IF NOT EXISTS policy_import_job (
    job_id VARCHAR(64) PRIMARY KEY,
    file_id VARCHAR(64) NOT NULL REFERENCES policy_file(file_id) ON DELETE CASCADE,
    step VARCHAR(64) NOT NULL,
    state VARCHAR(64) NOT NULL,
    counts_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    field_mapping_report JSONB NOT NULL DEFAULT '{}'::jsonb,
    error_message TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 12. 会话、消息、临时家庭事实与滚动摘要
CREATE TABLE IF NOT EXISTS conversation (
    session_id VARCHAR(64) PRIMARY KEY,
    title VARCHAR(256) NOT NULL,
    summary_text TEXT,
    model_profile_version VARCHAR(64),
    token_used INTEGER NOT NULL DEFAULT 0,
    compress_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS conversation_message (
    message_id VARCHAR(64) PRIMARY KEY,
    session_id VARCHAR(64) NOT NULL REFERENCES conversation(session_id) ON DELETE CASCADE,
    role VARCHAR(32) NOT NULL, -- user / assistant / system
    message_type VARCHAR(64) NOT NULL DEFAULT 'TEXT', -- TEXT / POLICY_RECOMMENDATIONS / MULTI_FAMILY_RECOMMENDATIONS / REQUEST_MISSING_FACTS
    text TEXT NOT NULL,
    structured_payload JSONB,
    request_id VARCHAR(64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_conv_msg_session ON conversation_message(session_id, created_at);

CREATE TABLE IF NOT EXISTS session_family_state (
    snapshot_id VARCHAR(64) PRIMARY KEY,
    session_id VARCHAR(64) NOT NULL REFERENCES conversation(session_id) ON DELETE CASCADE,
    family_ref_id VARCHAR(64) NOT NULL,
    family_display_name VARCHAR(128) NOT NULL DEFAULT '当前家庭',
    scenario_id VARCHAR(64), -- 假设情景分支ID，正式事实为空
    facts_json JSONB NOT NULL,
    version INTEGER NOT NULL DEFAULT 1,
    is_current BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_sfs_session_family ON session_family_state(session_id, family_ref_id, is_current);

CREATE TABLE IF NOT EXISTS conversation_summary (
    summary_id VARCHAR(64) PRIMARY KEY,
    session_id VARCHAR(64) NOT NULL REFERENCES conversation(session_id) ON DELETE CASCADE,
    summary_version INTEGER NOT NULL DEFAULT 1,
    through_message_id VARCHAR(64),
    summary_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 13. 匹配任务与结果快照
CREATE TABLE IF NOT EXISTS match_task (
    task_id VARCHAR(64) PRIMARY KEY,
    session_id VARCHAR(64) NOT NULL REFERENCES conversation(session_id) ON DELETE CASCADE,
    request_id VARCHAR(64),
    assessment_date VARCHAR(32) NOT NULL,
    catalog_revision INTEGER NOT NULL DEFAULT 1,
    reranker_mode VARCHAR(64) NOT NULL DEFAULT 'HYBRID_RRF_FALLBACK', -- ONLINE_RERANKER / HYBRID_RRF_FALLBACK
    state VARCHAR(32) NOT NULL DEFAULT 'COMPLETED',
    result_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 14. 模型注册表与配置
CREATE TABLE IF NOT EXISTS model_profile (
    profile_id VARCHAR(64) PRIMARY KEY,
    role VARCHAR(32) NOT NULL, -- chat / embedding / reranker / memory
    model_name VARCHAR(256) NOT NULL,
    endpoint_url VARCHAR(512) NOT NULL DEFAULT '',
    api_key_masked VARCHAR(128) NOT NULL DEFAULT '',
    capability_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    config_version INTEGER NOT NULL DEFAULT 1,
    status VARCHAR(32) NOT NULL DEFAULT 'STANDBY_FALLBACK', -- READY / OFFLINE_FALLBACK / STANDBY_FALLBACK
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 15. Outbox 事务事件表
CREATE TABLE IF NOT EXISTS outbox_event (
    event_id VARCHAR(64) PRIMARY KEY,
    event_type VARCHAR(64) NOT NULL,
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at TIMESTAMPTZ
);

