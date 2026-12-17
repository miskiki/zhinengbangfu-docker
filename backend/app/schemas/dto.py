"""接口层数据传输对象（DTO）：定义前后端交互的请求体与响应体结构，均由 Pydantic 校验。"""

from typing import Any, Optional, Literal
from pydantic import BaseModel, ConfigDict, Field


class ErrorBody(BaseModel):
    """统一错误体：承载错误码、提示文案、请求编号与是否可重试等排查信息。"""

    code: str
    message: str
    request_id: str
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)


class UnifiedErrorResponse(BaseModel):
    """统一错误响应外壳，所有失败接口都以 error 字段包裹 ErrorBody 返回。"""

    error: ErrorBody


class FieldMappingAnalysis(BaseModel):
    """政策表格导入的字段映射分析结果，说明识别到的业务列与被忽略的非业务列。"""

    total_columns: int
    recognized_business_count: int
    ignored_non_business_count: int
    business_columns: list[dict[str, str]]  # [{"raw_header": "...", "canonical_key": "...", "label": "..."}]
    ignored_columns: list[dict[str, str]]  # [{"raw_header": "...", "reason": "..."}]
    template_type: str  # e.g. "39列省市县工具箱样本(31业务+8溯源)" or "异构政策表(自动语义识别)"


class ImportJobDTO(BaseModel):
    """政策导入任务状态快照，供前端轮询展示导入进度与字段映射报告。"""

    job_id: str
    file_id: str
    file_name: str
    file_size: int
    step: str
    state: str
    counts: dict[str, int]
    field_mapping_report: Optional[FieldMappingAnalysis] = None
    error_message: Optional[str] = None
    created_at: str
    updated_at: str


class PolicyMeasureSummaryDTO(BaseModel):
    """政策举措列表项摘要，用于政策库列表页展示核心字段而无需加载全文。"""

    measure_id: str
    version_id: str
    canonical_name: str
    category_1: str
    category_2: Optional[str] = None
    category_3: Optional[str] = None
    category_path: list[str] = Field(default_factory=list)
    category_display: str = ""
    category_level: int = 0
    category_level_label: str = ""
    category_detailed_display: str = ""
    policy_attribute: str
    region_text: str
    year: Optional[str] = None
    target_groups_text: Optional[str] = None
    conditions_summary: str
    amount_display: str
    source_doc_title: str
    status: str
    rule_approval_state: str
    has_official_attachment: bool = False
    source_ref_id: Optional[str] = None


class PolicyFileSummaryDTO(BaseModel):
    """已上传政策文件摘要，包含文件元信息、角色与解析出的政策条数。"""

    file_id: str
    name: str
    mime: str
    size: int
    sha256: str
    uploaded_at: str
    file_role: str
    measure_count: int
    schema_analysis: Optional[dict[str, Any]] = None


class PolicyDetailDTO(BaseModel):
    """政策举措详情，聚合正文、适用条件、金额规格、规则 JSON 与来源文档等完整信息。"""

    measure_id: str
    version_id: str
    canonical_name: str
    category_1: str
    category_2: Optional[str] = None
    category_3: Optional[str] = None
    category_path: list[str] = Field(default_factory=list)
    category_display: str = ""
    category_level: int = 0
    category_level_label: str = ""
    category_detailed_display: str = ""
    policy_attribute: str
    region_text: str
    applicable_regions: list[str]
    year: Optional[str] = None
    valid_from: Optional[str] = None
    valid_to: Optional[str] = None
    content_text: str
    target_groups_text: str
    conditions_text: str
    support_method: Optional[str] = None
    benefit_category: Optional[str] = None
    amount_spec: dict[str, Any]
    workflow_spec: dict[str, Any]
    dimension_tags: dict[str, Any]
    status: str
    rule_version_id: Optional[str] = None
    rule_approval_state: str
    rule_json: dict[str, Any]
    document_info: dict[str, Any]
    source_preview: dict[str, Any]
    match_context: Optional[dict[str, Any]] = None


class ReviewUpdateRequest(BaseModel):
    """人工复核提交请求：可修改措施名称、条件、正文、金额、区域与规则 JSON，并选择存草稿或审核发布。"""

    rule_version_id: str
    title: Optional[str] = None
    conditions_text: Optional[str] = None
    content_text: Optional[str] = None
    amount_display: Optional[str] = None
    region_text: Optional[str] = None
    rule_json: Optional[dict[str, Any]] = None
    review_note: Optional[str] = None
    action: Literal["SAVE_DRAFT", "APPROVE_PUBLISH"] = "SAVE_DRAFT"


class RecommendationItemDTO(BaseModel):
    """单条政策推荐结果，包含资格判定状态、缺失事实、匹配理由与来源依据。"""

    measure_id: str
    policy_version_id: str
    rule_version_id: Optional[str] = None
    beneficiaries: list[dict[str, Optional[str]]] = Field(default_factory=list)
    category_primary: str
    category_secondary: Optional[str] = None
    category_tertiary: Optional[str] = None
    # 逐级多级分类路径（一级 → 二级 → 三级 → 未来四级/五级…），兼容未来任意深度扩展
    category_path: list[str] = Field(default_factory=list)
    measure_title: str
    short_summary: str
    policy_attribute: str
    eligibility_status: Literal[
        "MATCHED_CONDITIONS",
        "PENDING_FACTS",
        "NOT_MATCHED",
        "ALREADY_RECEIVED",
        "POLICY_UNVERIFIED",
        "POLICY_CONFLICT",
        # 语义对症判断判为“不对症”后的参考线索：属于模型结论，不是家庭缺信息，
        # 前端按“参考”展示且不计入待核验数量。
        "SEMANTIC_MISFIT",
        "ERROR",
    ]
    eligibility_label: str
    missing_fields: list[str] = Field(default_factory=list)
    verification_scope: Optional[str] = None
    verification_summary: Optional[str] = None
    matched_reasons: list[str] = Field(default_factory=list)
    amount_display: str
    source_ref_ids: list[str] = Field(default_factory=list)
    region_text: Optional[str] = None
    regional_versions: list["RecommendationItemDTO"] = Field(default_factory=list)
    combination_notice: Optional[str] = None
    difference_summary: Optional[str] = None
    source_documents: list[str] = Field(default_factory=list)
    retrieval_sources: list[str] = Field(default_factory=list)
    recommended_action: str = "点击查看详情与核验条件"
    implement_department: str = ""
    # 语义对症判断结果（由在线对症判断写入，供归因与前端展示）
    semantic_reason: Optional[str] = None
    fit_note: Optional[str] = None
    # 对症判定档位：FIT/PARTIAL/MISFIT；批量结果经 DTO 校验后仍保留，前端据此显示“参考”标签
    fit_verdict: Optional[Literal["FIT", "PARTIAL", "MISFIT"]] = None
    # 未来发展意愿辅助推荐标记（由农户发展意愿问卷或自由文本发展意愿触发）
    willingness_assisted: bool = False
    willingness_tag: Optional[str] = None


class FamilyRecommendationGroupDTO(BaseModel):
    """按家庭聚合的推荐结果分组，汇总该户已匹配政策、线索与待补充问题。"""

    family_ref_id: str
    family_display_name: str
    extracted_facts_summary: str
    household_facts: Optional[dict[str, Any]] = None
    survey_profile: Optional[dict[str, Any]] = None
    auxiliary_insights: list[str] = Field(default_factory=list)
    advisories: list[dict[str, Any]] = Field(default_factory=list)
    policy_count: int
    items: list[RecommendationItemDTO]
    policy_leads: list[RecommendationItemDTO] = Field(default_factory=list)
    pending_questions: list[str] = Field(default_factory=list)
    coverage_gaps: list[dict[str, Any]] = Field(default_factory=list)
    pipeline_trace: Optional[dict[str, Any]] = None


class ChatMessageResponseDTO(BaseModel):
    """对话消息响应，按 message_type 区分纯文本、单户推荐、多户推荐与补全事实请求。"""

    message_id: str
    session_id: str
    role: str
    message_type: Literal[
        "TEXT",
        "POLICY_RECOMMENDATIONS",
        "MULTI_FAMILY_RECOMMENDATIONS",
        "REQUEST_MISSING_FACTS",
    ]
    text: str
    match_task_id: Optional[str] = None
    reranker_mode: Optional[str] = None
    family_groups: list[FamilyRecommendationGroupDTO] = Field(default_factory=list)
    completeness: str = "COMPLETE_WITH_PENDING_FACTS"
    catalog_revision: int = 1
    family_snapshot_ids: list[str] = Field(default_factory=list)
    context_usage: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class CreateConversationRequest(BaseModel):
    """创建会话请求，mode 决定进入推荐模式还是智能体模式。"""

    mode: Literal["recommend", "agent"] = "recommend"


class SendMessageRequest(BaseModel):
    """发送消息请求，可携带聚焦政策、随消息提交的调研问卷、家庭资源与外部辅助数据（医保/部门数据等）。"""

    model_config = ConfigDict(extra="allow")

    text: str
    request_id: Optional[str] = None
    focus_measure_id: Optional[str] = None
    surveys: list["MemberSurveyInputDTO"] = Field(default_factory=list)
    family_resources: Optional["FamilyResourceInputDTO"] = None
    auxiliary_data: Optional[dict[str, Any]] = None
    # 任意未来外部数据表（如医保表/教育表/残联表/农业台账/多表列表），由大模型统一抽取拼接
    data_tables: Optional[Any] = None


class SurveyQAItemDTO(BaseModel):
    """问卷中的单个问答对，question 为题干、answer 为农户回答原文。"""

    question: str = ""
    answer: str = ""


class FamilyResourceInputDTO(BaseModel):
    """家庭资源禀赋输入，记录各类土地/水域面积及无资源、其他意愿等补充信息。"""

    cultivated_land_mu: Optional[float] = None
    forest_land_mu: Optional[float] = None
    retired_land_mu: Optional[float] = None
    fruit_land_mu: Optional[float] = None
    pasture_land_mu: Optional[float] = None
    water_area_mu: Optional[float] = None
    no_resources: Optional[bool] = None
    other_willingness: Optional[str] = None


class MemberSurveyInputDTO(BaseModel):
    """单个家庭成员的农户发展意愿问卷输入，覆盖收入来源、种养类型、贷款与务工意向等题目。"""

    member_name: str = "家庭成员"
    q1_income_way: Optional[str] = None  # FARMING / MIGRANT_WORK / ENTREPRENEURSHIP / NONE or 中文
    q2_farming_type: Optional[str] = None  # PLANTING / BREEDING / BOTH or 中文
    q3_plant_types: list[str] = Field(default_factory=list)
    q4_breed_types: list[str] = Field(default_factory=list)
    q5_loan_intent: Optional[str] = None  # WILLING / NOT_NEEDED / DECLINED or 中文
    q6_work_location: Optional[str] = None  # NEARBY / IN_PROVINCE / OUT_PROVINCE / UNDECIDED or 中文
    q7_skill_intent: Optional[bool] = None
    q7_skill_types: list[str] = Field(default_factory=list)
    q8_public_job_intent: Optional[bool] = None
    qa_pairs: list[SurveyQAItemDTO] = Field(default_factory=list)
    raw_text: Optional[str] = None


class BatchMemberInput(BaseModel):
    """批量匹配中的家庭成员输入，包含年龄、健康、劳动能力、参保与教育等结构化事实字段。"""

    role_name: str = "家庭成员"
    age: Optional[int] = Field(default=None, ge=0, le=150)
    health_tags: list[str] = Field(default_factory=list)
    labor_capacity: Optional[str] = None
    # 就业状态与稳定性：供规则 2 判定"有劳动力但未务工/就业不稳"
    employment_status: Optional[Literal["EMPLOYED", "UNEMPLOYED", "NO_LABOR", "UNKNOWN"]] = None
    employment_stability: Optional[Literal["STABLE", "UNSTABLE", "UNKNOWN"]] = None
    is_student: Optional[bool] = None
    medicare_enrolled: Optional[bool] = None
    resident_medicare: Optional[bool] = None
    employee_medicare: Optional[bool] = None
    currently_unemployed: Optional[bool] = None
    employee_pension_enrolled: Optional[bool] = None
    receives_pension: Optional[bool] = None
    receives_dibao: Optional[bool] = None
    receives_tek: Optional[bool] = None
    jiangxi_hukou: Optional[bool] = None
    education_stage: Optional[str] = None
    pension_insurance_enrolled: Optional[bool] = None
    out_of_province_work_months: Optional[int] = Field(default=None, ge=0)
    pension_contribution_phase: Optional[bool] = None
    confirmed_out_of_province_work: Optional[bool] = None
    pregnant: Optional[bool] = None
    newborn: Optional[bool] = None
    gestational_weeks: Optional[float] = Field(default=None, ge=0, le=45)
    birth_age_hours: Optional[float] = Field(default=None, ge=0)
    discharged: Optional[bool] = None
    thalassemia_tested: Optional[bool] = None
    hearing_screen_result: Optional[Literal["PASSED", "FAILED", "MISSED"]] = None
    boarding: Optional[bool] = None
    first_business: Optional[bool] = None
    business_in_province: Optional[bool] = None
    months_since_graduation: Optional[int] = Field(default=None, ge=0)
    business_operation_months: Optional[int] = Field(default=None, ge=0)
    formal_referral: Optional[bool] = None
    in_province_care: Optional[bool] = None
    triple_medical_settlement: Optional[bool] = None
    local_income_self_pay_ratio: Optional[float] = Field(default=None, ge=0)
    desc: Optional[str] = None


class BatchFamilyInput(BaseModel):
    """批量匹配中的单个家庭输入，聚合户籍、收入、住房、成员、问卷与外部辅助数据（保留扩展字段不丢弃）。"""

    model_config = ConfigDict(extra="allow")

    household_jiangxi_hukou: Optional[bool] = None
    same_household_register: Optional[bool] = None
    family_id: Optional[str] = Field(default=None, max_length=128)
    family_name: Optional[str] = Field(default=None, max_length=128)
    region: Optional[str] = None
    identities: list[str] = Field(default_factory=list)
    poverty_causes: list[str] = Field(default_factory=list)
    health_tags: list[str] = Field(default_factory=list)
    labor_capacity: Optional[str] = None
    household_size: Optional[int] = Field(default=None, ge=1, le=50)
    annual_household_income: Optional[float] = None
    annual_per_capita_income: Optional[float] = None
    rigid_expenses: Optional[float] = None
    # 收入分项：供规则 2/3 判定"工资性收入是否为 0"
    wage_income: Optional[float] = None
    business_income: Optional[float] = None
    transfer_income: Optional[float] = None
    property_income: Optional[float] = None
    pension_insurance_enrolled: Optional[bool] = None
    confirmed_out_of_province_work: Optional[bool] = None
    has_student: Optional[bool] = None
    has_medical_need: bool = False
    has_housing_need: bool = False
    housing_units: Optional[int] = Field(default=None, ge=0)
    housing_hazard_grade: Optional[Literal["A", "B", "C", "D"]] = None
    housing_aid_audience: Optional[bool] = None
    disaster_housing_damage: Optional[bool] = None
    has_industry_need: bool = False
    need_categories: list[str] = Field(default_factory=list)
    members: list[BatchMemberInput] = Field(default_factory=list)
    surveys: list[MemberSurveyInputDTO] = Field(default_factory=list)
    family_resources: Optional[FamilyResourceInputDTO] = None
    auxiliary_data: Optional[dict[str, Any]] = None
    # 任意未来扩展业务数据表（支持字典表名->行列表、表对象列表或嵌套 JSON），由大模型动态读取融合
    data_tables: Optional[Any] = None
    raw_text: Optional[str] = None
    household_info: Optional[str] = None
    text: Optional[str] = None
    content: Optional[str] = None


class BatchRecommendationRequest(BaseModel):
    """批量政策匹配请求，支持分片提交、单项能力开关与多户家庭清单。"""

    request_id: Optional[str] = None
    batch_task_id: Optional[str] = None
    batch_chunk_index: Optional[int] = Field(default=None, ge=1)
    batch_chunk_total: Optional[int] = Field(default=None, ge=1)
    batch_size_limit: int = Field(default=500, ge=1, le=2000)
    include_unverified_leads: bool = True
    use_online_rerank: Optional[bool] = None
    use_chat_extract: Optional[bool] = None
    use_clause_verify: Optional[bool] = None
    use_chat_attribution: Optional[bool] = None
    families: list[BatchFamilyInput] = Field(default_factory=list)
    raw_text: Optional[str] = None
    household_info: Optional[str] = None
    text: Optional[str] = None
    content: Optional[str] = None


class BatchRecommendationTableRow(BaseModel):
    """批量匹配结果表格中的一行，对应某户的某条政策推荐，保留完整字段便于前端展示与导出。"""

    seq: int
    family_id: str
    category: str
    category_secondary: Optional[str] = None
    category_tertiary: Optional[str] = None
    category_path: list[str] = Field(default_factory=list)
    measure_id: str
    policy_version_id: Optional[str] = None
    rule_version_id: Optional[str] = None
    beneficiaries: list[dict[str, Optional[str]]] = Field(default_factory=list)
    measure_title: str
    short_summary: str = ""
    region_text: str
    amount_display: str
    policy_attribute: str
    eligibility_status: str
    eligibility_label: str
    reason: str = ""
    matched_reasons: list[str] = Field(default_factory=list)
    missing_fields: list[str] = Field(default_factory=list)
    verification_scope: Optional[str] = None
    verification_summary: Optional[str] = None
    implement_department: str = ""
    semantic_reason: Optional[str] = None
    fit_verdict: Optional[str] = None
    fit_note: Optional[str] = None
    willingness_assisted: bool = False
    willingness_tag: Optional[str] = None
    source_documents: list[str] = Field(default_factory=list)
    source_ref_ids: list[str] = Field(default_factory=list)


class BatchFamilyRecommendationResult(BaseModel):
    """单户批量匹配结果，含状态码、完整家庭识别画像、意愿画像、匹配政策条目、表格行与待补充问题。"""

    family_id: str
    family_display_name: str
    status_code: int
    status_label: str
    message: str
    extracted_facts_summary: str = ""
    household_facts: Optional[dict[str, Any]] = None
    survey_profile: Optional[dict[str, Any]] = None
    auxiliary_insights: list[str] = Field(default_factory=list)
    attribution: str = ""
    policy_count: int = 0
    items: list[RecommendationItemDTO] = Field(default_factory=list)
    policy_leads: list[RecommendationItemDTO] = Field(default_factory=list)
    recommendation_table: list[BatchRecommendationTableRow] = Field(default_factory=list)
    pending_questions: list[str] = Field(default_factory=list)
    # 仅提示：养老险种「疑似职工养老」等人工留意事项，不参与任何资格判定
    advisories: list[dict[str, Any]] = Field(default_factory=list)
    coverage_gaps: list[dict[str, Any]] = Field(default_factory=list)
    pipeline_trace: Optional[dict[str, Any]] = None


class BatchRecommendationResponse(BaseModel):
    """批量匹配整体响应，汇总总户数、匹配户数、无效户数与逐户结果列表。"""

    code: int
    status_label: str
    message: str
    request_id: str
    batch_task_id: Optional[str] = None
    total_families: int
    matched_families: int
    invalid_families: int
    catalog_revision: int = 1
    memory_released: bool = True
    batch_summary: Optional[dict[str, Any]] = None
    results: list[BatchFamilyRecommendationResult] = Field(default_factory=list)


class ModelProfileUpdateRequest(BaseModel):
    """模型配置更新请求，按角色（对话/向量/重排/记忆）指定模型名称、地址与密钥。"""

    role: Literal["chat", "embedding", "reranker", "memory"]
    model_name: str
    profile_id: Optional[str] = None
    nickname: Optional[str] = None
    endpoint_url: Optional[str] = ""
    api_key: Optional[str] = None
    capability_json: dict[str, Any] = Field(default_factory=dict)

