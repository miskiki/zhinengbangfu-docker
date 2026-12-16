"""数据库 ORM 模型定义：覆盖行政区划、政策文件/条款/规则、向量索引、导入任务、会话与匹配任务等表。"""

from datetime import datetime, timezone
from typing import Any, Optional
from sqlalchemy import (
    String,
    Integer,
    BigInteger,
    Boolean,
    Text,
    DateTime,
    ForeignKey,
    JSON,
    Index,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> datetime:
    """返回带时区的当前 UTC 时间，统一各表创建/更新时间的时间基准。"""
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    """SQLAlchemy 声明式模型基类，所有 ORM 表模型均继承自它。"""
    pass


class AdministrativeRegion(Base):
    """行政区划表，按 code 存储省/市/县/镇的名称与上级区划。"""

    __tablename__ = "administrative_region"

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    parent_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    level: Mapped[str] = mapped_column(String(32), nullable=False)  # PROVINCE / CITY / COUNTY / TOWN


class PolicyFile(Base):
    """政策原始文件表，记录上传文件的对象存储键、哈希、大小与文件角色（正文/附件）。"""

    __tablename__ = "policy_file"

    file_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    mime: Mapped[str] = mapped_column(String(128), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    preview_key: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    file_role: Mapped[str] = mapped_column(String(32), default="PRIMARY")  # PRIMARY / ATTACHMENT
    schema_analysis_json: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)


class PolicyDocument(Base):
    """政策文档表，承载文号、发文机关、发文日期与核验状态等公文级元信息。"""

    __tablename__ = "policy_document"

    document_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    file_id: Mapped[Optional[str]] = mapped_column(String(64), ForeignKey("policy_file.file_id"), nullable=True)
    title: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    doc_no: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    issuer: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    issue_region: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    issued_on: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    doc_type: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    verification: Mapped[str] = mapped_column(String(64), default="AUTO_EXTRACTED")
    attachment_file_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("policy_file.file_id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PolicyMeasure(Base):
    """政策举措主表，保存举措的规范名称与多级分类，是版本化条目的稳定主体。"""

    __tablename__ = "policy_measure"

    measure_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    canonical_name: Mapped[str] = mapped_column(String(512), nullable=False, index=True)
    category_1: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    category_2: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    category_3: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    measure_kind: Mapped[str] = mapped_column(String(32), default="MEASURE")  # MEASURE / SERVICE
    policy_attribute: Mapped[str] = mapped_column(String(64), default="普惠")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PolicyMeasureVersion(Base):
    """政策举措版本表，保存某一版本的区域、有效期、正文、金额规格与发布状态等完整内容。"""

    __tablename__ = "policy_measure_version"

    version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    measure_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("policy_measure.measure_id", ondelete="CASCADE"), nullable=False, index=True
    )
    applicable_regions: Mapped[list[str]] = mapped_column(JSON, default=list)
    region_text: Mapped[Optional[str]] = mapped_column(String(512), nullable=True, index=True)
    year: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    valid_from: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    valid_to: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    target_groups_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    conditions_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    content_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    support_method: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    benefit_category: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    amount_spec: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    workflow_spec: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    dimension_tags: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(32), default="PUBLISHED", index=True)
    catalog_revision: Mapped[int] = mapped_column(Integer, default=1)
    keyword_terms: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PolicySourceRef(Base):
    """政策来源引用表，记录条款在原始文件中的定位、摘要、业务字段与引文哈希，用于溯源核验。"""

    __tablename__ = "policy_source_ref"

    source_ref_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    file_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("policy_file.file_id", ondelete="CASCADE"), nullable=False, index=True
    )
    locator_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    natural_summary: Mapped[str] = mapped_column(Text, nullable=False)
    business_fields_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    raw_all_fields_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    ignored_fields_json: Mapped[list[str]] = mapped_column(JSON, default=list)
    quote_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    extraction_method: Mapped[str] = mapped_column(String(64), default="STRUCTURED_EXCEL")


class PolicyMeasureSource(Base):
    """举措版本与来源引用/文档的多对多关联表，标明每条来源属于主条款还是补充材料。"""

    __tablename__ = "policy_measure_source"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("policy_measure_version.version_id", ondelete="CASCADE"), nullable=False, index=True
    )
    document_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("policy_document.document_id", ondelete="SET NULL"), nullable=True
    )
    source_ref_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("policy_source_ref.source_ref_id", ondelete="CASCADE"), nullable=False
    )
    relation_kind: Mapped[str] = mapped_column(String(64), default="PRIMARY_CLAUSE")


class PolicyRuleVersion(Base):
    """政策规则版本表，保存结构化规则 JSON 及其审核状态、审核人与审核意见。"""

    __tablename__ = "policy_rule_version"

    rule_version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("policy_measure_version.version_id", ondelete="CASCADE"), nullable=False, index=True
    )
    rule_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    schema_version: Mapped[str] = mapped_column(String(32), default="1.0")
    approved_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    review_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="PENDING_REVIEW", index=True)


class PolicyRelation(Base):
    """政策关系表，记录两条政策之间的衔接/冲突/互斥等关系及影响条款与证据引用。"""

    __tablename__ = "policy_relation"

    relation_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    from_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    to_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    relation_type: Mapped[str] = mapped_column(String(64), nullable=False)
    affected_clause: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    valid_range: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    evidence_ref: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    review_status: Mapped[str] = mapped_column(String(32), default="APPROVED")


class EmbeddingProfile(Base):
    """向量模型配置表，登记模型 ID、维度、相似度度量与切块策略，保证索引可复现。"""

    __tablename__ = "embedding_profile"

    embedding_profile_version: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_id: Mapped[str] = mapped_column(String(128), nullable=False)
    dimensions: Mapped[int] = mapped_column(Integer, default=1024)
    metric: Mapped[str] = mapped_column(String(32), default="cosine")
    normalize: Mapped[bool] = mapped_column(Boolean, default=True)
    chunk_strategy: Mapped[str] = mapped_column(String(64), default="MEASURE_CLAUSE_V1")
    status: Mapped[str] = mapped_column(String(32), default="ACTIVE")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PolicyChunk(Base):
    """政策文本分块表，保存用于检索的切块内容、关键词与向量，是召回的最小单元。"""

    __tablename__ = "policy_chunk"

    chunk_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    version_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("policy_measure_version.version_id", ondelete="CASCADE"), nullable=False, index=True
    )
    source_ref_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("policy_source_ref.source_ref_id", ondelete="SET NULL"), nullable=True
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    keyword_terms: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    embedding_profile_version: Mapped[str] = mapped_column(String(64), default="EMB_V1")
    embedding_json: Mapped[Optional[list[float]]] = mapped_column(JSON, nullable=True)


class PolicySearchVector(Base):
    """政策检索向量表，按 chunk 一对一存放索引键与浮点向量，供在线向量召回使用。"""

    __tablename__ = "policy_search_vector"

    chunk_id: Mapped[str] = mapped_column(
        ForeignKey("policy_chunk.chunk_id", ondelete="CASCADE"), primary_key=True
    )
    index_key: Mapped[str] = mapped_column(String(96), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(JSON, nullable=False)


class PolicyImportJob(Base):
    """政策导入任务表，跟踪导入步骤、状态、统计计数、字段映射报告与失败原因。"""

    __tablename__ = "policy_import_job"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    file_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("policy_file.file_id", ondelete="CASCADE"), nullable=False, index=True
    )
    step: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(64), nullable=False)
    counts_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    field_mapping_report: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class Conversation(Base):
    """会话表，记录会话标题、摘要、归属用户、模型配置与 token 用量、压缩次数及过期时间。"""

    __tablename__ = "conversation"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    summary_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    model_profile_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    token_used: Mapped[int] = mapped_column(Integer, default=620)
    compress_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class ConversationMessage(Base):
    """会话消息表，保存每条消息的角色、类型、文本与结构化载荷（如推荐结果）。"""

    __tablename__ = "conversation_message"

    message_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversation.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    message_type: Mapped[str] = mapped_column(String(64), default="TEXT")
    text: Mapped[str] = mapped_column(Text, nullable=False)
    structured_payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    request_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class SessionFamilyState(Base):
    """会话家庭状态快照表，保存家庭事实 JSON 与版本号，is_current 标识当前生效快照。"""

    __tablename__ = "session_family_state"

    snapshot_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversation.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    family_ref_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    family_display_name: Mapped[str] = mapped_column(String(128), default="当前家庭")
    scenario_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    facts_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    version: Mapped[int] = mapped_column(Integer, default=1)
    is_current: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class ConversationSummary(Base):
    """会话摘要表，按版本保存上下文压缩后的摘要 JSON 及覆盖到的最后一条消息。"""

    __tablename__ = "conversation_summary"

    summary_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversation.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    summary_version: Mapped[int] = mapped_column(Integer, default=1)
    through_message_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class MatchTask(Base):
    """匹配任务表，保存一次匹配评估的日期、政策目录版本、重排模式与完整结果 JSON。"""

    __tablename__ = "match_task"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversation.session_id", ondelete="CASCADE"), nullable=False, index=True
    )
    request_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    assessment_date: Mapped[str] = mapped_column(String(32), nullable=False)
    catalog_revision: Mapped[int] = mapped_column(Integer, default=1)
    reranker_mode: Mapped[str] = mapped_column(String(64), default="HYBRID_RRF_FALLBACK")
    state: Mapped[str] = mapped_column(String(32), default="COMPLETED")
    result_json: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ModelProfile(Base):
    """模型配置档案表，按角色记录模型名、服务地址、脱敏密钥、能力声明与启用状态。"""

    __tablename__ = "model_profile"

    profile_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    role: Mapped[str] = mapped_column(String(32), nullable=False, index=True)  # chat / embedding / reranker / memory
    model_name: Mapped[str] = mapped_column(String(256), nullable=False)
    endpoint_url: Mapped[str] = mapped_column(String(512), default="")
    api_key_masked: Mapped[str] = mapped_column(String(128), default="")
    capability_json: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    config_version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(32), default="STANDBY_FALLBACK")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class OutboxEvent(Base):
    """事件发件箱表，暂存待投递的领域事件载荷并以 sent_at 标记投递完成，保证最终一致性。"""

    __tablename__ = "outbox_event"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class PolicyCauseProfile(Base):
    """政策语义画像表：记录每条政策"能解决哪些致贫原因、起什么作用、原文证据"。

    中文说明：由离线批处理调用大模型生成，按政策版本存储；同一版本同一算法版本
    （profile_revision）只有一条记录。该表只作为规则 1 的判定依据，不参与资格判定。
    """

    __tablename__ = "policy_cause_profile"
    __table_args__ = (
        UniqueConstraint("policy_version_id", "profile_revision", name="uq_cause_profile_version_rev"),
    )

    profile_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    policy_version_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("policy_measure_version.version_id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    causes: Mapped[list[str]] = mapped_column(JSON, default=list)
    problem_solved: Mapped[str] = mapped_column(Text, default="")
    effect: Mapped[str] = mapped_column(String(32), default="SERVICE")
    audience_hint: Mapped[list[str]] = mapped_column(JSON, default=list)
    evidence_quote: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[str] = mapped_column(String(16), default="LOW")
    model_name: Mapped[str] = mapped_column(String(128), default="")
    profile_revision: Mapped[int] = mapped_column(Integer, default=1, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class UserAccount(Base):
    """系统用户账号表，支持普通用户（user）与管理员（admin）角色分级权限控制。"""

    __tablename__ = "user_account"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    role: Mapped[str] = mapped_column(String(16), default="user", nullable=False, index=True)  # admin / user
    password_hash: Mapped[str] = mapped_column(String(256), nullable=False)
    department: Mapped[str] = mapped_column(String(128), default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class UserAuthSession(Base):
    """用户登录会话凭证表，仅存令牌 SHA-256 哈希，支持主动退出与禁用账号时即时吊销。"""

    __tablename__ = "user_auth_session"

    token_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("user_account.user_id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    client_ip: Mapped[str] = mapped_column(String(64), default="")
    user_agent: Mapped[str] = mapped_column(String(256), default="")
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class ApiClientCredential(Base):
    """外部子系统接口凭证表，用于局域网 HTTP 批量匹配链路的 API Key + HMAC-SHA256 签名校验。"""

    __tablename__ = "api_client_credential"

    client_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    api_key: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    api_secret: Mapped[str] = mapped_column(String(128), nullable=False)
    scopes: Mapped[list[str]] = mapped_column(JSON, default=lambda: ["batch:recommend", "policy:read"])
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)

