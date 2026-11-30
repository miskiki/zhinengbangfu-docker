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
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class AdministrativeRegion(Base):
    __tablename__ = "administrative_region"

    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    parent_code: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    level: Mapped[str] = mapped_column(String(32), nullable=False)  # PROVINCE / CITY / COUNTY / TOWN


class PolicyFile(Base):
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
        String(64), ForeignKey("policy_file.file_id"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)


class PolicyMeasure(Base):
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
    __tablename__ = "policy_search_vector"

    chunk_id: Mapped[str] = mapped_column(
        ForeignKey("policy_chunk.chunk_id", ondelete="CASCADE"), primary_key=True
    )
    index_key: Mapped[str] = mapped_column(String(96), nullable=False)
    embedding: Mapped[list[float]] = mapped_column(JSON, nullable=False)


class PolicyImportJob(Base):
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
    __tablename__ = "conversation"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    summary_text: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    model_profile_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    token_used: Mapped[int] = mapped_column(Integer, default=620)
    compress_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class ConversationMessage(Base):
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
    __tablename__ = "outbox_event"

    event_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utc_now)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

