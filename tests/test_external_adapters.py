"""外部数据适配层测试（只验证字段模型，不导入数据）。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))


def test_medical_record_dto_has_nine_fields():
    """医院调查表 DTO 必须包含 9 个医疗字段。"""
    from app.schemas.external_import import MedicalRecordDTO

    fields = set(MedicalRecordDTO.model_fields.keys())
    assert {
        "insurance_scheme", "insurance_status", "outpatient_total", "inpatient_total",
        "basic_insurance_reimbursed", "critical_insurance_reimbursed",
        "medical_assistance_reimbursed", "personal_paid", "personal_self_fee",
    } <= fields


def test_field_model_shape():
    """字段模型必须含 6 个属性。"""
    from app.schemas.external_import import FieldModel

    assert set(FieldModel.model_fields.keys()) == {
        "field", "label", "dtype", "required", "source_column", "note",
    }


def test_a_code_mapping_covers_14_codes():
    """A 码映射必须覆盖 14 个码且全部归一到 15 类内。"""
    from app.domain.matching.policy_categories import CATEGORY_SET
    from app.infrastructure.adapters.hainan_csv_adapter import A_CODE_MAP

    assert len(A_CODE_MAP) == 14
    assert A_CODE_MAP["A47"] == "其他教育帮扶"
    assert "A53" not in A_CODE_MAP
    for code, cat in A_CODE_MAP.items():
        assert cat in CATEGORY_SET, f"{code} -> {cat} 不在 15 类内"


def test_unmapped_cause_recorded_not_dropped():
    """不在官方 10 项内的原因必须记入 unmapped 告警。"""
    from app.infrastructure.adapters.hainan_csv_adapter import normalize_risk_value

    value, unmapped = normalize_risk_value("因安全饮水")
    assert value is None
    assert unmapped is True

    value2, unmapped2 = normalize_risk_value("缺劳动力")
    assert value2 == "因缺劳动力"
    assert unmapped2 is False


def test_probe_returns_53_fields():
    """户表字段模型必须 53 个。"""
    from app.infrastructure.adapters.hainan_csv_adapter import HainanCsvAdapter

    adapter = HainanCsvAdapter()
    probe = adapter.probe()
    assert probe["source_id"] == "hainan_csv"
    assert len(probe["household_fields"]) == 53
    assert len(probe["member_fields"]) == 5


def test_load_households_requires_explicit_path():
    """未提供路径时不得读取任何数据。"""
    from app.infrastructure.adapters.hainan_csv_adapter import HainanCsvAdapter

    adapter = HainanCsvAdapter()
    assert adapter.probe()["status"] == "READY_FOR_IMPORT"
    try:
        adapter.load_households()
        raised = False
    except FileNotFoundError:
        raised = True
    assert raised, "无数据文件时应显式报错，不能静默返回空"


def test_load_medical_records_raises_not_implemented():
    """医院数据源未接入时必须显式报错，不能返回空数据假装成功。"""
    from app.infrastructure.adapters.hospital_adapter import HospitalAdapter

    adapter = HospitalAdapter()
    probe = adapter.probe()
    assert probe["status"] == "NOT_CONNECTED"
    try:
        adapter.load_medical_records(["M001"])
        raised = False
    except NotImplementedError:
        raised = True
    assert raised


def test_registry_lists_two_sources():
    """注册表必须列出户表与医院两个数据源。"""
    from app.infrastructure.adapters.registry import get_all_sources

    sources = get_all_sources()
    ids = {s["source_id"] for s in sources}
    assert ids == {"hainan_csv", "hospital"}


def test_integration_schema_routes_registered():
    """三个 schema 接口必须注册在路由表上。"""
    from app.api.v1.endpoints import router

    paths = {r.path for r in router.routes}
    assert "/api/v1/integrations/sources" in paths
    assert "/api/v1/integrations/households/schema" in paths
    assert "/api/v1/integrations/medical/schema" in paths
