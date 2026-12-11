"""外部数据导入的字段模型 DTO。

中文说明：本模块只定义"字段长什么样"，不承担任何数据加载或落库职责。
适配层（infrastructure/adapters）按本文档的字段模型读取外部数据源。
"""

from typing import Optional

from pydantic import BaseModel, Field


class MedicalRecordDTO(BaseModel):
    """医院调查表记录：参保与医疗费用信息（后续接入，本次不加载）。"""

    insurance_scheme: Optional[str] = Field(default=None, description="参保险种")
    insurance_status: Optional[str] = Field(default=None, description="参保状态")
    outpatient_total: Optional[float] = Field(default=None, description="门诊总费用（元）")
    inpatient_total: Optional[float] = Field(default=None, description="住院总费用（元）")
    basic_insurance_reimbursed: Optional[float] = Field(default=None, description="基本医保报销（元）")
    critical_insurance_reimbursed: Optional[float] = Field(default=None, description="大病保险报销（元）")
    medical_assistance_reimbursed: Optional[float] = Field(default=None, description="医疗救助报销（元）")
    personal_paid: Optional[float] = Field(default=None, description="个人自付（元）")
    personal_self_fee: Optional[float] = Field(default=None, description="个人自费累计（元）")


class FieldModel(BaseModel):
    """单个外部字段的描述：供对接方自检字段是否齐全。"""

    field: str = Field(description="内部字段名（snake_case）")
    label: str = Field(description="中文标签")
    dtype: str = Field(description="数据类型：str/int/float/bool/enum")
    required: bool = Field(default=False, description="是否必需")
    source_column: str = Field(default="", description="源表列名")
    note: str = Field(default="", description="口径说明与注意事项")
