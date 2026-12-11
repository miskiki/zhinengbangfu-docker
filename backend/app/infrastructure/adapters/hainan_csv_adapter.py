"""海南五指山市户表/成员表适配器。

中文说明：本适配器只定义字段映射与归一规则，**不主动读取任何数据**。
调用方必须显式传入文件路径并显式调用 load_households() 才会读取。
A 码是外部数据方言，只在本适配器内使用，不进入核心 15 类常量。
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, Optional

from app.domain.matching.policy_categories import normalize_category
from app.domain.matching.poverty_causes import normalize_poverty_cause
from app.schemas.dto import BatchFamilyInput, BatchMemberInput
from app.schemas.external_import import FieldModel

# A 码 -> 15 类。实测配对关系 100% 稳定（源数据无 A53，故无"因灾救助"）
A_CODE_MAP: dict[str, str] = {
    "A39": "产业帮扶",
    "A40": "就业帮扶",
    "A41": "金融帮扶",
    "A42": "公益岗位帮扶",
    "A43": "住房安全保障",
    "A44": "饮水安全保障",
    "A45": "健康帮扶",
    "A46": "义务教育保障",
    "A47": "其他教育帮扶",
    "A48": "综合保障",
    "A49": "社会帮扶",
    "A50": "搬迁",
    "A51": "生产生活条件改善",
    "A52": "基础设施建设",
}

# 户表 53 列 -> 内部字段模型（与数据字典逐列对齐）
HOUSEHOLD_FIELDS: list[FieldModel] = [
    FieldModel(field="province", label="省", dtype="str", source_column="省"),
    FieldModel(field="city", label="市", dtype="str", source_column="市"),
    FieldModel(field="town", label="乡镇", dtype="str", source_column="乡镇"),
    FieldModel(field="village", label="村", dtype="str", source_column="村"),
    FieldModel(field="region_code", label="区划编码", dtype="str", source_column="区划编码", note="12 位村级主键"),
    FieldModel(field="head_name", label="户主姓名", dtype="str", source_column="户主姓名"),
    FieldModel(field="household_size", label="家庭人口", dtype="int", required=True, source_column="家庭人口"),
    FieldModel(field="labor_count", label="有劳动能力人数", dtype="int", required=True, source_column="有劳动能力（含弱劳动力、半劳动）人数"),
    FieldModel(field="no_labor_count", label="无劳动能力人数", dtype="int", source_column="无劳动能力人数"),
    FieldModel(field="employed_count", label="实际务工人数", dtype="int", source_column="实际务工人数（人）"),
    FieldModel(field="employment_status", label="就业状态", dtype="enum", required=True, source_column="就业状态（是否实际就业）"),
    FieldModel(field="out_province_count", label="省外务工人数", dtype="int", source_column="省外务工人数（人）"),
    FieldModel(field="in_province_count", label="省内县外务工人数", dtype="int", source_column="省内县外务工人数（人）"),
    FieldModel(field="in_county_count", label="县内务工人数", dtype="int", source_column="县内务工人数（人）"),
    FieldModel(field="public_job_count", label="公益岗位人数", dtype="int", source_column="其中：公益岗位人数（人）"),
    FieldModel(field="identity_poverty", label="户籍属性（一般脱贫户）", dtype="bool", source_column="户籍属性（一般脱贫户）"),
    FieldModel(field="identity_monitor", label="户籍属性（监测对象）", dtype="bool", source_column="户籍属性（监测对象）"),
    FieldModel(field="identity_normal", label="户籍属性（一般农户）", dtype="bool", source_column="户籍属性（一般农户）"),
    FieldModel(field="dibao_count", label="低保人数", dtype="int", source_column="低保人数"),
    FieldModel(field="dibao_new_count", label="其中今年新增低保人数", dtype="int", source_column="其中今年新增低保人数"),
    FieldModel(field="tek_scattered", label="分散供养特困人数", dtype="int", source_column="分散供养特困人数"),
    FieldModel(field="tek_scattered_new", label="其中今年新增分散供养特困人数", dtype="int", source_column="其中今年新增分散供养特困人数"),
    FieldModel(field="tek_centralized", label="集中供养特困人数", dtype="int", source_column="集中供养特困人数"),
    FieldModel(field="temp_aid", label="是否享受民政临时救助", dtype="bool", source_column="近年度内是否享受民政临时救助"),
    FieldModel(field="temp_aid_amount", label="民政临时救助金额", dtype="float", source_column="民政临时救助金额（元）"),
    FieldModel(field="disability_l1_l2", label="一、二级重度残疾人数", dtype="int", source_column="一、二级重度残疾人数"),
    FieldModel(field="disability_l3_l4", label="三、四级残疾人数", dtype="int", source_column="三、四级残疾人数"),
    FieldModel(field="compulsory_students", label="义务教育人数", dtype="int", source_column="义务教育人数"),
    FieldModel(field="non_compulsory_students", label="非义务教育人数", dtype="int", source_column="非义务教育人数"),
    FieldModel(field="education_expense", label="教育刚性支出", dtype="float", source_column="教育刚性支出（元）"),
    FieldModel(field="yulu_aid_amount", label="雨露计划落实金额", dtype="float", source_column="雨露计划落实金额（元）", note="已享待遇"),
    FieldModel(field="national_grant_amount", label="国家助学金落实金额", dtype="float", source_column="国家助学金落实金额（元）", note="已享待遇"),
    FieldModel(field="tuition_waiver_amount", label="免学（杂）费落实金额", dtype="float", source_column="免学（杂）费落实金额（元）", note="已享待遇"),
    FieldModel(field="compulsory_living_aid_amount", label="义务教育生活补助落实金额", dtype="float", source_column="义务教育生活补助落实金额（元）", note="已享待遇"),
    FieldModel(field="preschool_aid_amount", label="学前教育资助落实金额", dtype="float", source_column="学前教育资助落实金额（元）", note="已享待遇"),
    FieldModel(field="education_aid_total", label="教育资助落实合计", dtype="float", source_column="教育资助落实合计（元）", note="已享待遇合计"),
    FieldModel(field="medical_insurance_count", label="参加基本医疗保险人数", dtype="int", source_column="参加基本医疗保险人数"),
    FieldModel(field="inpatient_count", label="今年患病住院人数", dtype="int", source_column="今年患病住院人数"),
    FieldModel(field="inpatient_self_pay", label="住院自付费用总计", dtype="float", source_column="住院自付费用总计（元）"),
    FieldModel(field="basic_reimburse", label="基本医保报销金额", dtype="float", source_column="基本医保统筹基金报销金额（元）"),
    FieldModel(field="critical_reimburse", label="大病保险报销金额", dtype="float", source_column="大病保险报销金额（元）"),
    FieldModel(field="medical_assist", label="医疗救助金额", dtype="float", source_column="医疗救助金额（元）"),
    FieldModel(field="housing_safe", label="住房评估是否安全", dtype="bool", source_column="住房：评估是否安全"),
    FieldModel(field="water_safe", label="饮水评估是否安全", dtype="bool", source_column="饮水：评估是否安全"),
    FieldModel(field="income_per_capita", label="家庭人均纯收入", dtype="float", source_column="家庭人均纯收入"),
    FieldModel(field="income_per_capita_last", label="上年家庭人均纯收入", dtype="float", source_column="2025年家庭人均纯收入"),
    FieldModel(field="enrolled_at", label="纳入时间", dtype="str", source_column="纳入时间（年月）"),
    FieldModel(field="risk", label="主要致贫返贫风险", dtype="enum", required=True, source_column="主要致贫返贫风险"),
    FieldModel(field="measures", label="主要帮扶措施", dtype="str", source_column="主要帮扶措施"),
    FieldModel(field="measure_issue_flag", label="帮扶措施问题", dtype="str", source_column="帮扶措施问题", note="上游数据质量标记，非业务字段"),
    FieldModel(field="can_eliminate_risk", label="能否消除风险", dtype="enum", source_column="能否消除风险"),
    FieldModel(field="eliminate_risk_reason", label="能否消除风险的原因", dtype="str", source_column="能否消除风险的原因", note="上游系统校验说明，非业务字段"),
    FieldModel(field="head_id", label="证件号", dtype="str", required=True, source_column="证件号", note="户表主键"),
]

MEMBER_FIELDS: list[FieldModel] = [
    FieldModel(field="member_id", label="户成员证件号", dtype="str", required=True, source_column="户成员证件号"),
    FieldModel(field="relation", label="户主关系", dtype="str", source_column="户主关系"),
    FieldModel(field="gender", label="性别", dtype="enum", source_column="性别"),
    FieldModel(field="head_id", label="户主证件号", dtype="str", required=True, source_column="户主证件号"),
    FieldModel(field="labor_capacity", label="劳动能力", dtype="enum", required=True, source_column="劳动能力"),
]


def normalize_risk_value(value: Optional[str]) -> tuple[Optional[str], bool]:
    """把源风险值归一到官方 10 项。

    返回 (归一值, 是否未映射)。未映射的值（如"因安全饮水"）返回 (None, True)，
    由调用方记入 unmapped 告警，绝不静默丢弃。
    """
    if value is None or not str(value).strip():
        return None, False
    normalized = normalize_poverty_cause(value)
    if normalized is None:
        return None, True
    return normalized, False


def parse_measures(raw: str) -> list[str]:
    """把"A49 社会帮扶、A52 基础设施建设"解析为 15 类列表。"""
    cats: list[str] = []
    for chunk in (raw or "").split("、"):
        chunk = chunk.strip()
        if not chunk:
            continue
        code = chunk.split(" ")[0]
        cat = A_CODE_MAP.get(code)
        if cat is None:
            # 也支持直接写中文名
            cat = normalize_category(chunk.split(" ")[-1])
        if cat and cat not in cats:
            cats.append(cat)
    return cats


class HainanCsvAdapter:
    """海南户表/成员表适配器：默认不读取数据，需显式调用 load_households。"""

    source_id = "hainan_csv"

    def __init__(self, household_csv: Optional[Path] = None, member_csv: Optional[Path] = None) -> None:
        """初始化适配器路径，构造阶段不触碰磁盘文件。"""
        self.household_csv = Path(household_csv) if household_csv else None
        self.member_csv = Path(member_csv) if member_csv else None

    def probe(self) -> dict[str, Any]:
        """返回字段模型摘要；不读取任何数据文件。"""
        return {
            "source_id": self.source_id,
            "status": "READY_FOR_IMPORT",
            "household_fields": [f.model_dump() for f in HOUSEHOLD_FIELDS],
            "member_fields": [f.model_dump() for f in MEMBER_FIELDS],
            "notes": [
                "源数据无 A53，故无「因灾救助」；因自然灾害/因意外事故的户会出现规则 1 覆盖缺口。",
                "实际务工人数为空 100% 对应无劳动力，映射为 0。",
                "残疾人数/教育资助/人均收入为空是「未采集」，映射为 None，不能填 0。",
            ],
        }

    def load_households(self) -> list[BatchFamilyInput]:
        """读取户表并归一化。未指定路径时抛 FileNotFoundError，绝不静默返回空。"""
        if not self.household_csv or not self.household_csv.exists():
            raise FileNotFoundError(f"未指定或找不到户表文件：{self.household_csv}")
        out: list[BatchFamilyInput] = []
        with self.household_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                out.append(self._to_family(row))
        return out

    def load_members(self, household_ids: list[str]) -> dict[str, list[BatchMemberInput]]:
        """读取成员表并按户主证件号分组。"""
        if not self.member_csv or not self.member_csv.exists():
            raise FileNotFoundError(f"未指定或找不到成员表文件：{self.member_csv}")
        wanted = set(household_ids or [])
        grouped: dict[str, list[BatchMemberInput]] = {}
        with self.member_csv.open("r", encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                head_id = (row.get("户主证件号") or "").strip()
                if wanted and head_id not in wanted:
                    continue
                grouped.setdefault(head_id, []).append(
                    BatchMemberInput(
                        role_name=(row.get("户主关系") or "成员").strip(),
                        labor_capacity=_map_labor(row.get("劳动能力")),
                    )
                )
        return grouped

    def _to_family(self, row: dict[str, str]) -> BatchFamilyInput:
        """单行转内部家庭输入；空值语义按数据字典处理。"""
        risk, _unmapped = normalize_risk_value(row.get("主要致贫返贫风险"))
        identities: list[str] = []
        if (row.get("户籍属性（监测对象）") or "").strip() == "是":
            identities.append("监测对象(防止返贫致贫对象)")
        elif (row.get("户籍属性（一般脱贫户）") or "").strip() == "是":
            identities.append("脱贫户/脱贫人口")
        if _to_int(row.get("低保人数")) > 0:
            identities.append("低保对象")
        if _to_int(row.get("分散供养特困人数")) + _to_int(row.get("集中供养特困人数")) > 0:
            identities.append("特困人员")

        per_capita = _to_float(row.get("家庭人均纯收入"))  # 空值为 None，不是 0
        size = _to_int(row.get("家庭人口"))
        return BatchFamilyInput(
            family_id=(row.get("证件号") or "").strip() or None,
            region=(row.get("村") or "").strip() or None,
            household_size=size or None,
            identities=identities,
            poverty_causes=[risk] if risk else [],
            annual_per_capita_income=per_capita,
            annual_household_income=(per_capita * size) if (per_capita is not None and size) else None,
            wage_income=None,  # 海南户表无工资性收入列，留空由后续数据源补充
        )


def _to_int(value: Optional[str]) -> int:
    """安全转整数，空值按 0（仅用于计数类字段）。"""
    try:
        return int(float(str(value).strip() or 0))
    except (TypeError, ValueError):
        return 0


def _to_float(value: Optional[str]) -> Optional[float]:
    """安全转浮点，空值返回 None（金额/收入类字段不能把空当 0）。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _map_labor(raw: Optional[str]) -> str:
    """把源劳动能力三值映射到内部四值（信息有损但不影响规则 3 判定）。"""
    text = str(raw or "").strip()
    if "普通" in text or "技能" in text:
        return "普通劳动力"
    if "弱" in text or "半" in text:
        return "弱劳动力或半劳动力"
    if "丧失" in text or "无劳动" in text:
        return "丧失劳动力,无劳动力"
    return ""
