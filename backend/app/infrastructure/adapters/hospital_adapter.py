"""医院调查表适配器（占位，本次不接入）。

中文说明：本适配器只定义字段模型与接入说明，不连接任何真实数据源。
后续接入时需补齐：参保险种枚举、金额单位、时间口径（按次/按年）。
"""

from typing import Any

from app.schemas.external_import import FieldModel, MedicalRecordDTO

HOSPITAL_FIELDS: list[FieldModel] = [
    FieldModel(field="insurance_scheme", label="参保险种", dtype="enum", required=True, source_column="参保险种"),
    FieldModel(field="insurance_status", label="参保状态", dtype="enum", required=True, source_column="参保状态"),
    FieldModel(field="outpatient_total", label="门诊总费用", dtype="float", source_column="门诊总费用"),
    FieldModel(field="inpatient_total", label="住院总费用", dtype="float", source_column="住院总费用"),
    FieldModel(field="basic_insurance_reimbursed", label="基本医保报销", dtype="float", source_column="基本医保报销"),
    FieldModel(field="critical_insurance_reimbursed", label="大病保险报销", dtype="float", source_column="大病保险报销"),
    FieldModel(field="medical_assistance_reimbursed", label="医疗救助报销", dtype="float", source_column="医疗救助报销"),
    FieldModel(field="personal_paid", label="个人自付", dtype="float", source_column="个人自付"),
    FieldModel(field="personal_self_fee", label="个人自费累计", dtype="float", source_column="个人自费累计"),
]


class HospitalAdapter:
    """医院调查表数据源：字段模型就绪，数据接入待后续。"""

    source_id = "hospital"

    def probe(self) -> dict[str, Any]:
        """返回字段模型与连接状态；不连接任何真实数据源。"""
        return {
            "source_id": self.source_id,
            "status": "NOT_CONNECTED",
            "fields": [f.model_dump() for f in HOSPITAL_FIELDS],
            "notes": ["医院调查表数据源尚未接入；本适配器仅提供字段模型。"],
        }

    def load_medical_records(self, member_ids: list[str]) -> dict[str, MedicalRecordDTO]:
        """未接入时必须显式报错，禁止返回空数据假装成功。"""
        raise NotImplementedError("医院调查表数据源尚未接入；请先补齐字段口径与接入配置。")
