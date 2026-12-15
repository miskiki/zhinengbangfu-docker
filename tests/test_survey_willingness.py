"""Unit and integration tests for Farmer Development Willingness Survey matching."""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.config import settings
from app.domain.conversation.extractor import HouseholdFactExtractor
from app.domain.survey.interpreter import SurveyInterpreter
from app.infrastructure.db.models import (
    Base,
    ModelProfile,
    PolicyChunk,
    PolicyDocument,
    PolicyFile,
    PolicyMeasure,
    PolicyMeasureSource,
    PolicyMeasureVersion,
    PolicyRuleVersion,
    PolicySourceRef,
)
from app.infrastructure.db.session import SyncToAsyncSessionAdapter, get_db
from app.main import app


def _make_test_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    return engine, factory


async def _seed_county_toolbox_catalog(db):
    """Seed representative county toolbox policies (planting, breeding, skill, public job, loan, medical)."""
    for role in ("chat", "embedding", "reranker", "memory"):
        db.add(
            ModelProfile(
                profile_id=f"MP_{role.upper()}_SURVEY",
                role=role,
                model_name=f"offline-{role}",
                endpoint_url="",
                api_key_masked="",
                capability_json={"active": True, "dimensions": 2560, "max_batch": 10, "timeout_sec": 3},
                status="STANDBY_FALLBACK",
            )
        )

    db.add(
        PolicyFile(
            file_id="PF_TOOLBOX_01",
            sha256="hash_toolbox_01",
            name="县级帮扶工具箱测试库.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            object_key="/tmp/toolbox.xlsx",
            size=2048,
            file_role="PRIMARY",
        )
    )
    db.add(
        PolicyDocument(
            document_id="DOC_TOOLBOX_01",
            file_id="PF_TOOLBOX_01",
            title="泰和县2026年县级帮扶工具箱汇总",
            doc_no="泰扶字〔2026〕1号",
            issuer="泰和县农业农村局",
        )
    )

    measures = [
        {
            "measure_id": "PM_PLANT_CAMELLIA",
            "version_id": "PMV_PLANT_CAMELLIA",
            "rule_id": "PRV_PLANT_CAMELLIA",
            "src_id": "SRC_PLANT_CAMELLIA",
            "title": "重点帮扶人口产业差异化奖补",
            "cat1": "产业帮扶",
            "cat2": "种植业",
            "cat3": "油茶",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫户、防止返贫监测对象",
            "cond": "新造油茶林1亩以上，通过县林业或农业部门验收",
            "amount": "1000元/亩",
            "dept": "泰和县农业农村局",
            "rule": {
                "scope": "FAMILY",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "family.has_industry_need", "op": "EQ", "value": True},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_PLANT_RICE",
            "version_id": "PMV_PLANT_RICE",
            "rule_id": "PRV_PLANT_RICE",
            "src_id": "SRC_PLANT_RICE",
            "title": "种植业补助标准",
            "cat1": "产业帮扶",
            "cat2": "种植业",
            "cat3": "水稻",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫户、防止返贫监测对象",
            "cond": "种植优质水稻2亩以上",
            "amount": "200元/亩",
            "dept": "泰和县农业农村局",
            "rule": {
                "scope": "FAMILY",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "family.has_industry_need", "op": "EQ", "value": True},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_PLANT_TEA",
            "version_id": "PMV_PLANT_TEA",
            "rule_id": "PRV_PLANT_TEA",
            "src_id": "SRC_PLANT_TEA",
            "title": "重点帮扶人口产业差异化奖补",
            "cat1": "产业帮扶",
            "cat2": "种植业",
            "cat3": "茶叶",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫户、防止返贫监测对象",
            "cond": "发展生态茶园种植并通过验收",
            "amount": "800元/亩",
            "dept": "泰和县农业农村局",
            "rule": {
                "scope": "FAMILY",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "family.has_industry_need", "op": "EQ", "value": True},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_PLANT_LILY",
            "version_id": "PMV_PLANT_LILY",
            "rule_id": "PRV_PLANT_LILY",
            "src_id": "SRC_PLANT_LILY",
            "title": "重点帮扶人口产业差异化奖补",
            "cat1": "产业帮扶",
            "cat2": "种植业",
            "cat3": "百合",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫户、防止返贫监测对象",
            "cond": "种植百合1亩以上",
            "amount": "600元/亩",
            "dept": "泰和县农业农村局",
            "rule": {
                "scope": "FAMILY",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "family.has_industry_need", "op": "EQ", "value": True},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_BREED_PIG",
            "version_id": "PMV_BREED_PIG",
            "rule_id": "PRV_BREED_PIG",
            "src_id": "SRC_BREED_PIG",
            "title": "养殖业补助标准",
            "cat1": "产业帮扶",
            "cat2": "养殖业",
            "cat3": "生猪",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫户、防止返贫监测对象",
            "cond": "养殖生猪出栏2头以上",
            "amount": "300元/头",
            "dept": "泰和县农业农村局",
            "rule": {
                "scope": "FAMILY",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "family.has_industry_need", "op": "EQ", "value": True},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_BREED_CATTLE",
            "version_id": "PMV_BREED_CATTLE",
            "rule_id": "PRV_BREED_CATTLE",
            "src_id": "SRC_BREED_CATTLE",
            "title": "重点帮扶人口产业差异化奖补",
            "cat1": "产业帮扶",
            "cat2": "养殖业",
            "cat3": "肉牛",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫户、防止返贫监测对象",
            "cond": "养殖肉牛1头以上",
            "amount": "1500元/头",
            "dept": "泰和县农业农村局",
            "rule": {
                "scope": "FAMILY",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "family.has_industry_need", "op": "EQ", "value": True},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_BREED_CHICKEN",
            "version_id": "PMV_BREED_CHICKEN",
            "rule_id": "PRV_BREED_CHICKEN",
            "src_id": "SRC_BREED_CHICKEN",
            "title": "重点帮扶人口产业差异化奖补",
            "cat1": "产业帮扶",
            "cat2": "养殖业",
            "cat3": "鸡",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫户、防止返贫监测对象",
            "cond": "养殖泰和乌鸡或土鸡30羽以上",
            "amount": "15元/羽",
            "dept": "泰和县农业农村局",
            "rule": {
                "scope": "FAMILY",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "family.has_industry_need", "op": "EQ", "value": True},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_SKILL_TRAINING",
            "version_id": "PMV_SKILL_TRAINING",
            "rule_id": "PRV_SKILL_TRAINING",
            "src_id": "SRC_SKILL_TRAINING",
            "title": "就业技能培训补贴",
            "cat1": "就业帮扶",
            "cat2": "技能培训",
            "cat3": "就业技能培训补贴",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫家庭劳动力、防止返贫监测对象劳动力",
            "cond": "参加烹饪、电焊、家政等就业技能培训并取得合格证书",
            "amount": "1200元/人",
            "dept": "泰和县人社局",
            "rule": {
                "scope": "PERSON",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "person.labor_capacity", "op": "IN", "value": ["普通劳动力", "技能劳动力"]},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_PUBLIC_JOB",
            "version_id": "PMV_PUBLIC_JOB",
            "rule_id": "PRV_PUBLIC_JOB",
            "src_id": "SRC_PUBLIC_JOB",
            "title": "乡村公益性岗位安置补贴（护林员、保洁员）",
            "cat1": "公益岗位帮扶",
            "cat2": "公益性岗位",
            "cat3": "护林员",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫户、监测对象中的弱劳动力、半劳动力或60周岁以上人员",
            "cond": "符合村级护林员、保洁员公益性岗位聘用条件",
            "amount": "800元/月",
            "dept": "泰和县人社局、林业局",
            "rule": {
                "scope": "PERSON",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                        {"field": "person.labor_capacity", "op": "IN", "value": ["弱劳动力或半劳动力"]},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_BIZ_SUBSIDY",
            "version_id": "PMV_BIZ_SUBSIDY",
            "rule_id": "PRV_BIZ_SUBSIDY",
            "src_id": "SRC_BIZ_SUBSIDY",
            "title": "一次性创业补贴",
            "cat1": "就业帮扶",
            "cat2": "创业",
            "cat3": "创业奖补",
            "region": "泰和县",
            "attr": "普惠",
            "target": "脱贫人口、返乡创业农民工",
            "cond": "首次创办小微企业或从事个体经营正常运营6个月以上",
            "amount": "5000元/人",
            "dept": "泰和县人社局",
            "rule": {
                "scope": "FAMILY",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                    ]
                },
            },
        },
        {
            "measure_id": "PM_MICRO_LOAN",
            "version_id": "PMV_MICRO_LOAN",
            "rule_id": "PRV_MICRO_LOAN",
            "src_id": "SRC_MICRO_LOAN",
            "title": "脱贫人口小额信贷贴息",
            "cat1": "金融帮扶",
            "cat2": "小额信贷",
            "cat3": "小额信贷",
            "region": "泰和县",
            "attr": "倾斜",
            "target": "脱贫户、监测对象",
            "cond": "5万元以下免担保免抵押小额贷款财政全额贴息",
            "amount": "最高5万元全额贴息",
            "dept": "泰和县农业农村局、金融办",
            "rule": {
                "scope": "FAMILY",
                "eligibility": {
                    "all": [
                        {"field": "family.region", "op": "REGION_APPLIES", "value": ["泰和县"]},
                        {"field": "family.identities", "op": "IN", "value": ["脱贫户/脱贫人口", "监测对象(防止返贫致贫对象)"]},
                    ]
                },
            },
        },
    ]

    for row_idx, item in enumerate(measures, start=2):
        db.add(
            PolicyMeasure(
                measure_id=item["measure_id"],
                canonical_name=item["title"],
                category_1=item["cat1"],
                category_2=item["cat2"],
                category_3=item["cat3"],
                policy_attribute=item["attr"],
            )
        )
        db.add(
            PolicyMeasureVersion(
                version_id=item["version_id"],
                measure_id=item["measure_id"],
                applicable_regions=[item["region"]],
                region_text=item["region"],
                target_groups_text=item["target"],
                conditions_text=item["cond"],
                content_text=f"{item['title']}（{item['cat2']}·{item['cat3']}）：{item['cond']}，{item['amount']}",
                amount_spec={"standard_value": item["amount"], "display_text": item["amount"]},
                workflow_spec={
                    "application_workflow": "向村委会及乡镇便民服务中心申报",
                    "implement_department": item["dept"],
                    "contact_phone": "0796-8630000",
                },
                status="PUBLISHED",
            )
        )
        db.add(
            PolicyRuleVersion(
                rule_version_id=item["rule_id"],
                version_id=item["version_id"],
                rule_json=item["rule"],
                status="APPROVED",
                review_note="approved",
            )
        )
        db.add(
            PolicySourceRef(
                source_ref_id=item["src_id"],
                file_id="PF_TOOLBOX_01",
                locator_json={"sheet": "政策汇总", "row_index": row_idx},
                natural_summary=f"工作表 政策汇总 第 {row_idx} 行：{item['title']} - {item['cat3']}",
                business_fields_json={"政策名称": item["title"], "三级分类": item["cat3"]},
                raw_all_fields_json={"政策名称": item["title"], "三级分类": item["cat3"]},
            )
        )
        db.add(
            PolicyMeasureSource(
                version_id=item["version_id"],
                document_id="DOC_TOOLBOX_01",
                source_ref_id=item["src_id"],
            )
        )
        db.add(
            PolicyChunk(
                chunk_id=f"CHK_{item['measure_id']}",
                version_id=item["version_id"],
                source_ref_id=item["src_id"],
                content=f"{item['region']} {item['title']} {item['cat1']} {item['cat2']} {item['cat3']} {item['cond']}",
                keyword_terms=f"{item['title']} {item['cat1']} {item['cat2']} {item['cat3']}",
            )
        )
    await db.commit()


def test_real_sample_1_and_2_multi_member_scoring_and_stacking():
    """
    真实1.png + 真实2.png 完整还原测试：
    - 家庭资源：*锦明户内耕地面积:3.62亩
    - *怀香：在家务农(3分) + 养殖鸡(3分) + 愿意申请免息小额贷款(3分) = 9分（高意愿）
    - *百寿：在家务农(3分) + 种植茶叶(3分) + 愿意申请免息小额贷款(3分) + 愿意从事村里的公益性岗位(2分) = 11分（高意愿，同人多意愿叠加）
    - 整户均分：(9 + 11) / 2 = 10.0分（高意愿）
    """
    real_survey_text = """发展意愿问卷
问：家庭资源情况
答：*锦明户内耕地面积:3.62亩
- *怀香
问：为了增加你家的收入，你更希望是在家务农、创业还是外出打工？
答：更希望通过在家务农的方式增加家庭收入。
问：如果想在家务农，是想搞点种植，还是养殖？
答：更倾向于开展养殖项目。
问：县里有些养殖补助，想具体养点什么？
答：计划具体养殖鸡
问：种植/养殖有没有启动资金？如果缺，现在有免息小额贷款（5万以下），不用找人担保、不用押东西，免利息，愿意申请吗？
答：愿意申请
- *百寿
问：为了增加你家的收入，你更希望是在家务农、创业还是外出打工？
答：更希望通过在家务农的方式增加家庭收入。
问：如果想在家务农，是想搞点种植，还是养殖？
答：更倾向于开展种植项目。
问：县里有些种植补助，想具体种点什么？
答：计划具体种植茶叶
问：种植/养殖有没有启动资金？如果缺，现在有免息小额贷款（5万以下），不用找人担保、不用押东西，免利息，愿意申请吗？
答：愿意申请
问：村里有护林员、保洁员这类公益性岗位，主要干巡查、打扫的活，您愿意干吗？
答：愿意从事村里的公益性岗位。
问：其他发展意愿
答：无"""

    profile = SurveyInterpreter.parse_and_analyze(survey_text=real_survey_text)
    assert profile["has_survey"] is True
    assert profile["family_resources"]["耕地面积"] == 3.62
    assert len(profile["member_surveys"]) == 2

    m_hx, m_bs = profile["member_surveys"]
    assert m_hx["member_name"] == "*怀香"
    assert m_hx["q1_income_way"] == "FARMING"
    assert m_hx["q2_farming_type"] == "BREEDING"
    assert m_hx["q4_breed_types"] == ["鸡"]
    assert m_hx["q5_loan_intent"] == "WILLING"
    assert m_hx["score"] == 9.0
    assert m_hx["level"] == "高意愿"

    assert m_bs["member_name"] == "*百寿"
    assert m_bs["q1_income_way"] == "FARMING"
    assert m_bs["q2_farming_type"] == "PLANTING"
    assert m_bs["q3_plant_types"] == ["茶叶"]
    assert m_bs["q5_loan_intent"] == "WILLING"
    assert m_bs["q8_public_job_intent"] is True
    assert m_bs["score"] == 11.0
    assert m_bs["level"] == "高意愿"

    assert profile["household_total_score"] == 10.0
    assert profile["household_willingness_level"] == "高意愿"

    directives = profile["directives"]
    assert directives["suppress_planting"] is False
    assert directives["supplement_planting"] is True
    assert "茶叶" in directives["target_plant_subtypes"]
    assert directives["supplement_breeding"] is True
    assert "鸡" in directives["target_breed_subtypes"]
    assert directives["supplement_public_job"] is True
    assert directives["prefer_micro_loan"] is True


def test_word_doc_scoring_examples_and_multi_member_average():
    """
    验证 Word 文档中的评分公式与整户平均分标准：
    - 3人家庭得分分别为 8分（创业4+贷款3=7，或务农3+种油茶3+公益岗2=8）、6分（外出务工2+省内2+学烹饪2=6）、4分（创业4）
    - 整户总分 = (8 + 6 + 4) / 3 = 6.0 分 -> 中意愿
    """
    profile = SurveyInterpreter.parse_and_analyze(
        structured_surveys=[
            {
                "member_name": "成员甲",
                "q1_income_way": "在家务农",
                "q2_farming_type": "种植",
                "q3_plant_types": ["油茶"],
                "q8_public_job_intent": True,
            },
            {
                "member_name": "成员乙",
                "q1_income_way": "外出打工",
                "q6_work_location": "本省内",
                "q7_skill_intent": True,
                "q7_skill_types": ["烹饪", "电焊"],
            },
            {
                "member_name": "成员丙",
                "q1_income_way": "创业",
            },
        ]
    )
    scores = [m["score"] for m in profile["member_surveys"]]
    assert scores == [8.0, 6.0, 4.0]
    assert [m["level"] for m in profile["member_surveys"]] == ["高意愿", "中意愿", "低意愿"]
    assert profile["household_total_score"] == 6.0
    assert profile["household_willingness_level"] == "中意愿"
    # 成员甲有种植油茶意愿，故整户不应弱化种植业
    assert profile["directives"]["suppress_planting"] is False
    assert profile["directives"]["supplement_planting"] is True
    assert profile["directives"]["supplement_skill"] is True
    assert profile["directives"]["supplement_public_job"] is True


def test_survey_matching_interventions_end_to_end():
    """
    端到端验证问卷对推荐结果的四大核心干预逻辑：
    1. 创业/外出务工意向：即便家庭档案耕地面积较大（18亩），也弱化并将种植业政策降权后置到 items 末尾；
    2. 种植（油茶、水稻）/ 养殖（生猪、肉牛）意向：即使档案尚未实际种养，面向未来精准增补对应三级分类（油茶/生猪）为未来发展意愿辅助推荐，同时不误推无关品类（如百合）；
    3. 技能学习意向（烹饪/电焊）与公益性岗位意向（护林员/保洁员）：保留问卷意向，无劳动能力证据时不得替代资格判定；
    4. 结构化字段输入与问答文本输入结果一致，异常数据优雅降级。
    """

    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_county_toolbox_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.chat_complete", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", new=AsyncMock(return_value=(None, "HYBRID_RRF_FALLBACK"))),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    # 场景1：家庭档案有18亩耕地（触发种植业匹配），但问卷意向为“创业”，验证种植业政策降权后置到末尾
                    resp_demote = (
                        await client.post(
                            "/api/v1/recommendations/batch",
                            json={
                                "families": [
                                    {
                                        "family_id": "FAM_DEMOTE_01",
                                        "raw_text": (
                                            "家在泰和县，是脱贫户，户内耕地面积18亩，种植水稻18亩。\n"
                                            "发展意愿问卷\n"
                                            "问：为了增加你家的收入，你更希望是在家务农、创业还是外出打工？\n"
                                            "答：更希望通过创业的方式增加家庭收入。\n"
                                            "问：种植/养殖有没有启动资金？如果缺，现在有免息小额贷款（5万以下），愿意申请吗？\n"
                                            "答：愿意申请"
                                        ),
                                    }
                                ]
                            },
                        )
                    ).json()
                    res_demote = resp_demote["results"][0]
                    items_demote = res_demote["items"]
                    assert len(items_demote) >= 2
                    # 首推项应为非种植业政策（如创业补贴、小额信贷），种植业政策全部后置在列表末尾
                    non_planting_indices = [
                        i for i, it in enumerate(items_demote) if it["category_secondary"] != "种植业"
                    ]
                    planting_indices = [
                        i for i, it in enumerate(items_demote) if it["category_secondary"] == "种植业"
                    ]
                    assert non_planting_indices and planting_indices
                    assert max(non_planting_indices) < min(planting_indices)
                    for p_idx in planting_indices:
                        assert any(
                            "[发展意愿弱化]" in r for r in items_demote[p_idx]["matched_reasons"]
                        )

                    # 场景2：家庭档案无任何种养规模条件，通过结构化问卷与文本问卷分别提交：
                    # 成员1想种油茶、成员2想养生猪、成员3想学电焊技能、成员4愿意干公益性岗位
                    resp_supp = (
                        await client.post(
                            "/api/v1/recommendations/batch",
                            json={
                                "families": [
                                    {
                                        "family_id": "FAM_SUPP_STRUCT",
                                        "region": "泰和县",
                                        "identities": ["脱贫户/脱贫人口"],
                                        "surveys": [
                                            {
                                                "member_name": "*怀香",
                                                "q1_income_way": "在家务农",
                                                "q2_farming_type": "种植",
                                                "q3_plant_types": ["油茶"],
                                                "q5_loan_intent": "愿意申请",
                                            },
                                            {
                                                "member_name": "*百寿",
                                                "q1_income_way": "在家务农",
                                                "q2_farming_type": "养殖",
                                                "q4_breed_types": ["生猪"],
                                                "q8_public_job_intent": True,
                                            },
                                            {
                                                "member_name": "*建国",
                                                "q1_income_way": "外出打工",
                                                "q6_work_location": "外省",
                                                "q7_skill_intent": True,
                                                "q7_skill_types": ["电焊"],
                                            },
                                        ],
                                    },
                                    {
                                        "family_id": "FAM_SUPP_TEXT",
                                        "raw_text": (
                                            "家在泰和县，是脱贫户，家庭年收入16000元。\n"
                                            "发展意愿问卷\n"
                                            "- *怀香\n"
                                            "问：为了增加你家的收入，你更希望是在家务农、创业还是外出打工？\n"
                                            "答：更希望通过在家务农的方式增加家庭收入。\n"
                                            "问：如果想在家务农，是想搞点种植，还是养殖？\n"
                                            "答：更倾向于开展种植项目。\n"
                                            "问：县里有些种植补助，想具体种点什么？\n"
                                            "答：计划具体种植油茶\n"
                                            "问：种植/养殖有没有启动资金？愿意申请吗？\n"
                                            "答：愿意申请\n"
                                            "- *百寿\n"
                                            "问：为了增加你家的收入，你更希望是在家务农、创业还是外出打工？\n"
                                            "答：更希望通过在家务农的方式增加家庭收入。\n"
                                            "问：如果想在家务农，是想搞点种植，还是养殖？\n"
                                            "答：更倾向于开展养殖项目。\n"
                                            "问：县里有些养殖补助，想具体养点什么？\n"
                                            "答：计划具体养殖生猪\n"
                                            "问：村里有护林员、保洁员这类公益性岗位，您愿意干吗？\n"
                                            "答：愿意从事村里的公益性岗位。\n"
                                            "- *建国\n"
                                            "问：为了增加你家的收入，你更希望是在家务农、创业还是外出打工？\n"
                                            "答：更希望通过外出打工的方式增加家庭收入。\n"
                                            "问：外出打工是倾向在哪里打工？\n"
                                            "答：外省\n"
                                            "问：想学点什么技能更好打工？\n"
                                            "答：想学电焊"
                                        ),
                                    },
                                ]
                            },
                        )
                    ).json()

                    by_id = {r["family_id"]: r for r in resp_supp["results"]}
                    for fid in ("FAM_SUPP_STRUCT", "FAM_SUPP_TEXT"):
                        fam_res = by_id[fid]
                        assert fam_res["status_code"] == 0
                        assert "发展意愿：" in fam_res["extracted_facts_summary"]
                        item_ids = {it["measure_id"] for it in fam_res["items"]}
                        # 面向未来的种植/养殖三级分类政策（油茶/生猪）应精准增补为未来发展意愿辅助推荐；
                        # 冲突品类（百合）严禁误推；无劳动能力事实的技能/公益岗仍不突破劳动能力硬规则。
                        assert {"PM_PLANT_CAMELLIA", "PM_BREED_PIG"}.issubset(item_ids)
                        assert "PM_PLANT_LILY" not in item_ids
                        for mid in ("PM_PLANT_CAMELLIA", "PM_BREED_PIG"):
                            it_row = next(it for it in fam_res["items"] if it["measure_id"] == mid)
                            assert it_row.get("willingness_assisted") is True
                            assert any("[发展意愿增补]" in r for r in it_row["matched_reasons"])
                        assert item_ids.isdisjoint({"PM_SKILL_TRAINING", "PM_PUBLIC_JOB"})
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())


def test_survey_degradation_and_feature_flag_rollback():
    """验证畸形问卷数据安全降级，以及 ENABLE_SURVEY_MATCHING 开关一键回退。"""
    # 1. 空问卷或无意义问答自动降级为 has_survey=False
    empty_prof = SurveyInterpreter.parse_and_analyze(
        survey_text="问：其他发展意愿\n答：无",
        structured_surveys=[{"member_name": "空成员"}],
    )
    assert empty_prof["has_survey"] is False

    # 2. 关闭 ENABLE_SURVEY_MATCHING 时不激活干预
    from app.domain.survey.optimizer import SurveyOptimizer

    valid_prof = SurveyInterpreter.parse_and_analyze(
        structured_surveys=[{"member_name": "张三", "q1_income_way": "创业"}]
    )
    assert valid_prof["has_survey"] is True
    assert SurveyOptimizer.is_active(valid_prof) is True

    old_flag = settings.ENABLE_SURVEY_MATCHING
    try:
        settings.ENABLE_SURVEY_MATCHING = False
        assert SurveyOptimizer.is_active(valid_prof) is False
    finally:
        settings.ENABLE_SURVEY_MATCHING = old_flag


def test_conversation_endpoint_real_sample_and_multimember_conflict_protection():
    """
    验证对话推荐接口：
    1. 真实样例1+2（*怀香养殖鸡 + *百寿种植茶叶+公益岗）在对话接口中正确增补 3 类政策进 items；
    2. 多成员意向冲突保护（成员A外出打工 + 成员B在家种植油茶）：不弱化种植业且正确增补油茶政策；
    3. 无问卷家庭：完全走原有主匹配逻辑，不注入任何 [发展意愿增补] 或 [发展意愿弱化]。
    """

    async def scenario():
        engine, factory = _make_test_db()
        async with SyncToAsyncSessionAdapter(factory()) as seed_db:
            await _seed_county_toolbox_catalog(seed_db)

        async def override_get_db():
            async with SyncToAsyncSessionAdapter(factory()) as db:
                yield db

        app.dependency_overrides[get_db] = override_get_db
        try:
            with (
                patch("app.infrastructure.models.gateway.ModelGateway.chat_complete", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.embed_candidates", new=AsyncMock(return_value=None)),
                patch("app.infrastructure.models.gateway.ModelGateway.rerank_candidates", new=AsyncMock(return_value=(None, "HYBRID_RRF_FALLBACK"))),
            ):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    # 1. 对话接口 + 真实样例1/2（*怀香养鸡 + *百寿种茶叶+公益岗）
                    conv1 = (await client.post("/api/v1/conversations", json={"mode": "recommend"})).json()
                    resp1 = (
                        await client.post(
                            f"/api/v1/conversations/{conv1['session_id']}/messages",
                            json={
                                "text": (
                                    "家在泰和县，是脱贫户。\n"
                                    "发展意愿问卷\n"
                                    "问：家庭资源情况\n"
                                    "答：*锦明户内耕地面积:3.62亩\n"
                                    "- *怀香\n"
                                    "问：为了增加你家的收入，你更希望是在家务农、创业还是外出打工？\n"
                                    "答：更希望通过在家务农的方式增加家庭收入。\n"
                                    "问：如果想在家务农，是想搞点种植，还是养殖？\n"
                                    "答：更倾向于开展养殖项目。\n"
                                    "问：县里有些养殖补助，想具体养点什么？\n"
                                    "答：计划具体养殖鸡\n"
                                    "问：种植/养殖有没有启动资金？愿意申请吗？\n"
                                    "答：愿意申请\n"
                                    "- *百寿\n"
                                    "问：为了增加你家的收入，你更希望是在家务农、创业还是外出打工？\n"
                                    "答：更希望通过在家务农的方式增加家庭收入。\n"
                                    "问：如果想在家务农，是想搞点种植，还是养殖？\n"
                                    "答：更倾向于开展种植项目。\n"
                                    "问：县里有些种植补助，想具体种点什么？\n"
                                    "答：计划具体种植茶叶\n"
                                    "问：村里有护林员、保洁员这类公益性岗位，您愿意干吗？\n"
                                    "答：愿意从事村里的公益性岗位。"
                                )
                            },
                        )
                    ).json()
                    fg1 = resp1["family_groups"][0]
                    ids1 = {it["measure_id"] for it in fg1["items"]}
                    # 真实样例 1+2：养鸡与种茶叶对应三级分类面向未来精准增补，公益岗因无成员劳动能力档案不突破硬规则
                    assert {"PM_BREED_CHICKEN", "PM_PLANT_TEA"}.issubset(ids1)
                    assert "PM_PLANT_LILY" not in ids1
                    assert "PM_PUBLIC_JOB" not in ids1

                    # 2. 多成员意向冲突保护（一人外出务工 + 一人在家种植油茶 -> 不弱化种植业）
                    conv2 = (await client.post("/api/v1/conversations", json={"mode": "recommend"})).json()
                    resp2 = (
                        await client.post(
                            f"/api/v1/conversations/{conv2['session_id']}/messages",
                            json={
                                "text": "家在泰和县，是脱贫户，户内耕地面积10亩，实际种植油茶5亩。",
                                "surveys": [
                                    {"member_name": "儿子", "q1_income_way": "外出打工", "q6_work_location": "外省"},
                                    {
                                        "member_name": "户主",
                                        "q1_income_way": "在家务农",
                                        "q2_farming_type": "种植",
                                        "q3_plant_types": ["油茶"],
                                    },
                                ],
                            },
                        )
                    ).json()
                    fg2 = resp2["family_groups"][0]
                    camellia = next(
                        (it for it in fg2["items"] if it["measure_id"] == "PM_PLANT_CAMELLIA"), None
                    )
                    assert camellia is not None
                    assert not any("[发展意愿弱化]" in r for r in camellia["matched_reasons"])
                    assert any("[发展意愿增补]" in r for r in camellia["matched_reasons"])

                    # 3. 无问卷家庭回归：完全按原逻辑运行，无问卷标注
                    conv3 = (await client.post("/api/v1/conversations", json={"mode": "recommend"})).json()
                    resp3 = (
                        await client.post(
                            f"/api/v1/conversations/{conv3['session_id']}/messages",
                            json={"text": "家在泰和县，是脱贫户。"},
                        )
                    ).json()
                    fg3 = resp3["family_groups"][0]
                    assert "发展意愿：" not in fg3["extracted_facts_summary"]
                    for it in fg3["items"]:
                        assert not any("[发展意愿" in r for r in it["matched_reasons"])
        finally:
            app.dependency_overrides.clear()
            engine.dispose()

    asyncio.run(scenario())

