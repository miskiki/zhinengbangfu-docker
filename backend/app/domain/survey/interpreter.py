"""Survey parser, member linker, and willingness scoring/directive analyzer.

农户发展意愿问卷解析模块：把结构化问卷、问答对或原始文本解析为成员意愿记录，计算意愿分并生成检索干预指令。
"""

import logging
import re
from typing import Any, Optional

logger = logging.getLogger(__name__)

# 种植业与养殖业常见品类词典及县级工具箱 category_3 同义词映射
PLANT_SUBTYPE_SYNONYMS: dict[str, list[str]] = {
    "油茶": ["油茶", "茶油", "油茶林"],
    "水稻": ["水稻", "早稻", "中稻", "晚稻", "一季稻", "双季稻", "稻谷", "粮食", "粮"],
    "茶叶": ["茶叶", "茶园", "白茶", "绿茶", "红茶", "茶树", "茶"],
    "中药材": ["中药材", "药材", "艾草", "黄精", "白莲", "枳壳", "栀子"],
    "蔬菜": ["蔬菜", "大棚蔬菜", "西瓜", "香瓜", "辣椒", "萝卜", "红薯", "竹篙薯", "百合"],
    "水果": ["水果", "水果种植", "果业", "果树", "果木", "柑橘", "柑桔", "脐橙", "蜜柚", "柚子", "杨梅", "葡萄", "桃", "黄桃", "梨", "雪梨", "猕猴桃", "蓝莓", "火龙果", "林果"],
    "油菜": ["油菜", "油料作物", "花生", "芝麻"],
    "食用菌": ["食用菌", "香菇", "木耳", "蘑菇", "菌菇"],
    "玉米": ["玉米", "大豆", "旱粮"],
}

BREED_SUBTYPE_SYNONYMS: dict[str, list[str]] = {
    "生猪": ["生猪", "猪", "能繁母猪", "仔猪", "肉猪", "黑猪", "肥猪", "肥猪养殖"],
    "肉牛": ["肉牛", "牛", "母牛", "黄牛", "水牛", "犊牛", "肉牛养殖"],
    "羊": ["羊", "山羊", "湖羊", "肉羊", "黑山羊"],
    "鸡": ["鸡", "家禽", "肉禽", "蛋禽", "蛋禽（种禽）", "其他家禽", "禽类", "泰和乌鸡", "乌鸡", "土鸡", "肉鸡", "蛋鸡", "三黄鸡", "鸡鸭鹅", "鸡鸭鹅养殖"],
    "鸭": ["鸭", "麻鸭", "番鸭", "蛋鸭", "肉鸭", "水禽", "家禽", "肉禽", "蛋禽", "蛋禽（种禽）", "其他家禽", "禽类", "鸡鸭鹅", "鸡鸭鹅养殖"],
    "鹅": ["鹅", "肉鹅", "灰鹅", "狮头鹅", "朗德鹅", "水禽", "家禽", "肉禽", "其他家禽", "禽类", "鸡鸭鹅", "鸡鸭鹅养殖"],
    "家禽": ["家禽", "肉禽", "蛋禽", "蛋禽（种禽）", "水禽", "禽类", "其他家禽", "鸡", "鸭", "鹅", "土鸡", "肉鸡", "蛋鸡", "乌鸡", "麻鸭", "肉鸽", "鸡鸭鹅", "鸡鸭鹅养殖"],
    "家畜": ["家畜", "牲畜", "畜禽", "其他牲畜", "生猪", "猪", "肥猪", "肉牛", "牛", "羊", "山羊", "肉羊", "兔"],
    "水产养殖": ["水产养殖", "内陆水产养殖", "畜禽水产业", "水产", "养鱼", "鱼", "虾", "小龙虾", "泥鳅", "牛蛙", "甲鱼"],
    "蜜蜂": ["蜜蜂", "蜂蜜", "养蜂", "中蜂", "蜂", "蜜蜂养殖"],
    "兔": ["兔", "肉兔", "家兔"],
}

SKILL_SYNONYMS: dict[str, list[str]] = {
    "烹饪": ["烹饪", "厨师", "中式烹调", "面点", "烘焙", "餐饮"],
    "电焊": ["电焊", "焊工", "焊接", "电工"],
    "家政": ["家政", "月嫂", "育婴", "养老护理", "护工", "保姆"],
    "电商": ["电商", "直播", "计算机", "短视频"],
    "汽修": ["汽修", "汽车维修", "叉车", "挖掘机"],
}

_SURVEY_HEADER_RE = re.compile(
    r"(?:农户)?(?:发展|帮扶)?意愿(?:调研|调查)?(?:问卷|登记表|登记|表|记录)|"
    r"(?:农户|入户随访)?(?:发展|帮扶)?意向(?:调查|调研)?(?:登记表|登记|问卷|表|记录)|"
    r"(?:入户随访|农户)?(?:发展|帮扶)意向|家庭资源情况\s*[：:\n]|"
    r"(?:^|\n)\s*农户意见\s*[：:]|"
    r"(?:^|\n)\s*意愿等级\s*[：:]|"
    r"(?:^|\n)\s*为了增加家庭收入[，,]?\s*(?:农户)?[\u4e00-\u9fa5\*]{2,5}更倾向于|"
    r"(?:^|\n)\s*问\s*[：:\s]\s*(?:家庭资源情况|为了增加[你您]家的收入)"
)

_RESOURCE_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("耕地面积", re.compile(r"耕地(?:面积)?\s*[：:=为是]?\s*(\d+(?:\.\d+)?)\s*亩")),
    ("林地面积", re.compile(r"林地(?:面积)?\s*[：:=为是]?\s*(\d+(?:\.\d+)?)\s*亩")),
    ("退耕还林(草)面积", re.compile(r"退耕还林(?:\(草\)|（草）)?(?:面积)?\s*[：:=为是]?\s*(\d+(?:\.\d+)?)\s*亩")),
    ("林果面积", re.compile(r"林果(?:面积)?\s*[：:=为是]?\s*(\d+(?:\.\d+)?)\s*亩")),
    ("牧草地面积", re.compile(r"牧草地(?:面积)?\s*[：:=为是]?\s*(\d+(?:\.\d+)?)\s*亩")),
    ("水面面积", re.compile(r"水面(?:面积)?\s*[：:=为是]?\s*(\d+(?:\.\d+)?)\s*亩")),
]


def _willingness_level(score: float) -> str:
    """把 0~11 分的个人/整户意愿分映射为高意愿（≥8）、中意愿（≥5）、低意愿三档中文标签。"""
    if score >= 8.0:
        return "高意愿"
    if score >= 5.0:
        return "中意愿"
    return "低意愿"


def _expand_plant_terms(items: list[str]) -> list[str]:
    """把用户填写的种植品类扩展为同义词集合（去重保序），用于放宽政策文本匹配范围。"""
    expanded: list[str] = []
    for raw in items:
        clean = raw.strip()
        # 空值直接跳过，避免把空串混入检索词表
        if not clean:
            continue
        expanded.append(clean)
        for canonical, syns in PLANT_SUBTYPE_SYNONYMS.items():
            if clean in syns or any(s in clean for s in syns):
                expanded.append(canonical)
                expanded.extend(syns)
    # dict.fromkeys 去重同时保留首次出现的顺序
    return list(dict.fromkeys(expanded))


def _expand_breed_terms(items: list[str]) -> list[str]:
    """把用户填写的养殖品类扩展为同义词集合（去重保序），与种植品类扩展逻辑对称。"""
    expanded: list[str] = []
    for raw in items:
        clean = raw.strip()
        if not clean:
            continue
        expanded.append(clean)
        for canonical, syns in BREED_SUBTYPE_SYNONYMS.items():
            if clean in syns or any(s in clean for s in syns):
                expanded.append(canonical)
                expanded.extend(syns)
    return list(dict.fromkeys(expanded))


class SurveyInterpreter:
    """
    农户发展意愿调研问卷解析器、成员关联器与意愿分析器：
    - 支持结构化 DTO、问答对 (Q&A) 列表、以及混合在 raw_text 中的平台问卷文本；
    - 支持单人问卷、多人多份问卷、同人多项意愿叠加计分；
    - 异常安全：任何格式异常均优雅降级为 has_survey=False，绝不中断主流程。
    """

    @classmethod
    def split_archive_and_survey(cls, raw_text: str) -> tuple[str, str]:
        """
        将原始输入文本拆分为 (家庭基础档案文本, 调研问卷文本)。
        若未检测到问卷特征，返回 (raw_text, "")，确保无问卷家庭 100% 走原逻辑。
        """
        if not raw_text or not raw_text.strip():
            return raw_text, ""

        text = raw_text.strip()
        m_header = _SURVEY_HEADER_RE.search(text)
        # 命中问卷标题则一刀切分：标题前视为家庭档案，标题起视为问卷正文
        if m_header:
            idx = m_header.start()
            archive_part = text[:idx].strip()
            survey_part = text[idx:].strip()
            return archive_part, survey_part

        # 检查是否包含典型的问卷展示句式或问答对行
        lines = text.splitlines()
        archive_lines: list[str] = []
        survey_lines: list[str] = []
        in_survey_qa = False

        for line in lines:
            s = line.strip()
            if not s:
                continue
            if cls._is_survey_line(s):
                survey_lines.append(line)
                # 进入问答块后，紧随其后的“答：”行即使不含问卷特征也要归入问卷
                if re.match(r"^(?:问|Q\d*)\s*[：:\s]", s):
                    in_survey_qa = True
                continue
            if in_survey_qa and re.match(r"^(?:答|A\d*)\s*[：:\s]", s):
                survey_lines.append(line)
                in_survey_qa = False
                continue
            # 一旦出现非问卷行，问答块即视为结束，防止把后续档案内容误收进问卷
            in_survey_qa = False
            archive_lines.append(line)

        if survey_lines:
            return "\n".join(archive_lines).strip(), "\n".join(survey_lines).strip()
        return raw_text, ""

    @staticmethod
    def _is_survey_line(line: str) -> bool:
        """判断单行文本是否属于问卷内容：匹配成员标题、资源面积行或典型问卷句式。"""
        if re.match(
            r"^(?:问|答)\s*[：:\s]|"
            r"^[-—⊞⊟□■*]*\s*\*[A-Za-z0-9\u4e00-\u9fa5]{1,8}\s*[-—]*$|"
            r"^【?[\*A-Za-z\u4e00-\u9fa5]{1,10}】?户内(?:耕地|林地|退耕还林|林果|牧草地|水面)面积",
            line,
        ):
            return True
        survey_sentence_patterns = (
            r"为了增加[你您]家的收入.*?(?:在家务农|创业|外出打工)",
            r"更希望通过(?:在家务农|外出打工|外出务工|创业)的方式增加家庭收入",
            r"不想通过上述方式增加家庭收入",
            r"如果想在家务农，是想搞点种植，还是养殖",
            r"更倾向于开展(?:种植|养殖)项目",
            r"县里有些(?:种植|养殖)补助，想具体(?:种|养)点什么",
            r"针对(?:种植|养殖)需求，.*?计划具体(?:种植|养殖)",
            r"^计划具体(?:种植|养殖)[\u4e00-\u9fa5A-Za-z0-9、，,]+",
            r"种植/养殖有没有启动资金.*?(?:免息小额贷款|愿意申请吗)",
            r"对于(?:种植|养殖|创业).*?(?:启动资金|免息、无需担保抵押的小额贷款)",
            r"外出打工是倾向在哪里打工",
            r"选择外出打工，倾向于在.*?(?:地区务工|打工)",
            r"想学点什么技能更好打工",
            r"为更好地开展打工相关工作.*?(?:想学|不想学)技能",
            r"村里有护林员、保洁员这类公益性岗位.*?(?:愿意干吗|公益性岗位)",
            r"(?:愿意|不愿意)从事村里的公益性岗位",
            r"^其他发展意愿\s*[：:]?",
            r"^(?:农户意见|帮扶意见|帮扶意向|发展意向|产业意向|养殖意向|种植意向|就业意向|技能意向|贷款意向)\s*[：:]",
            r"农户意向调查登记",
            r"^意愿等级\s*[：:]",
            r"为了增加家庭收入[，,]?\s*(?:农户)?[\u4e00-\u9fa5\*]{1,6}更倾向于",
            r"参与(?:种植|养殖)产业|具体倾向(?:种植|养殖|省外|省内|就近)",
            r"发展(?:种植|养殖|创业)(?:不)?需要启动资金",
        )
        return any(re.search(pat, line) for pat in survey_sentence_patterns)

    @classmethod
    def parse_and_analyze(
        cls,
        *,
        survey_text: str = "",
        structured_surveys: Optional[list[Any]] = None,
        structured_resources: Optional[Any] = None,
        household_members: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """
        统一解析结构化问卷与文本问卷，关联家庭成员，计算个体与整户意愿分，生成干预指令。
        """
        try:
            return cls._parse_and_analyze_impl(
                survey_text=survey_text,
                structured_surveys=structured_surveys,
                structured_resources=structured_resources,
                household_members=household_members or [],
            )
        except Exception as exc:
            logger.warning("survey.parse_degraded error_type=%s", type(exc).__name__)
            return cls.empty_profile()

    @staticmethod
    def empty_profile() -> dict[str, Any]:
        """返回空的调研画像骨架：无调研、无资源、无成员意愿，作为解析失败或未提供问卷时的兜底结构。"""
        return {
            "has_survey": False,
            "family_resources": {},
            "member_surveys": [],
            "household_total_score": 0.0,
            "household_willingness_level": "",
            "other_willingness": "",
            "summary_label": "",
            "retrieval_keywords": [],
            "directives": {
                "suppress_planting": False,
                "suppress_unrelated_planting": False,
                "suppress_unrelated_breeding": False,
                "supplement_planting": False,
                "target_plant_subtypes": [],
                "expanded_plant_terms": [],
                "supplement_breeding": False,
                "target_breed_subtypes": [],
                "expanded_breed_terms": [],
                "supplement_skill": False,
                "target_skill_types": [],
                "supplement_public_job": False,
                "prefer_micro_loan": False,
                "prefer_entrepreneurship": False,
                "work_location_hints": [],
                "target_other_topics": [],
            },
        }

    @classmethod
    def _parse_and_analyze_impl(
        cls,
        *,
        survey_text: str,
        structured_surveys: Optional[list[Any]],
        structured_resources: Optional[Any],
        household_members: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """解析问卷文本与结构化问卷，合并家庭成员意愿，产出画像、指令与检索关键词等完整结果。"""
        family_resources: dict[str, Any] = {}
        other_willingness = ""
        member_records: list[dict[str, Any]] = []

        # 1. 解析结构化家庭资源
        if structured_resources:
            res_dict = (
                structured_resources.model_dump(exclude_none=True)
                if hasattr(structured_resources, "model_dump")
                else (dict(structured_resources) if isinstance(structured_resources, dict) else {})
            )
            field_map = {
                "cultivated_land_mu": "耕地面积",
                "forest_land_mu": "林地面积",
                "retired_land_mu": "退耕还林(草)面积",
                "fruit_land_mu": "林果面积",
                "pasture_land_mu": "牧草地面积",
                "water_area_mu": "水面面积",
            }
            for k, v in res_dict.items():
                if k in field_map and isinstance(v, (int, float)):
                    family_resources[field_map[k]] = float(v)
                elif k in [label for label, _ in _RESOURCE_PATTERNS] and isinstance(v, (int, float)):
                    family_resources[k] = float(v)
                elif k == "other_willingness" and v:
                    other_willingness = str(v).strip()

        # 2. 解析结构化成员问卷列表
        if structured_surveys:
            for idx, item in enumerate(structured_surveys, start=1):
                raw_obj = (
                    item.model_dump(exclude_none=True)
                    if hasattr(item, "model_dump")
                    else (dict(item) if isinstance(item, dict) else {})
                )
                parsed_mem = cls._parse_structured_member_survey(raw_obj, idx)
                if parsed_mem:
                    member_records.append(parsed_mem)

        # 3. 解析文本问卷（平台问答对 / 自然语言展示文本）
        if survey_text and survey_text.strip():
            txt_resources, txt_members, txt_other = cls._parse_survey_text(survey_text)
            for rk, rv in txt_resources.items():
                family_resources.setdefault(rk, rv)
            if txt_other and not other_willingness:
                other_willingness = txt_other
            # 按成员姓名去重合并或追加
            existing_by_name = {m["member_name"]: m for m in member_records}
            for tm in txt_members:
                if tm["member_name"] in existing_by_name:
                    cls._merge_member_survey(existing_by_name[tm["member_name"]], tm)
                else:
                    member_records.append(tm)
                    existing_by_name[tm["member_name"]] = tm

        if not member_records:
            return cls.empty_profile()

        # 4. 关联家庭档案成员 + 计算每位成员意愿得分与等级
        scored_members: list[dict[str, Any]] = []
        for idx, mem in enumerate(member_records, start=1):
            linked_ref, linked_role = cls._link_household_member(
                mem.get("member_name") or f"问卷成员{idx}",
                household_members,
                idx,
            )
            mem["matched_member_ref_id"] = linked_ref
            mem["matched_role_name"] = linked_role
            cls._score_member_survey(mem)
            if cls._has_meaningful_answers(mem):
                scored_members.append(mem)

        if not scored_members:
            return cls.empty_profile()

        # 5. 计算整户总分（多成员算术平均分）与意愿等级
        total_score = round(
            sum(m["score"] for m in scored_members) / len(scored_members), 2
        )
        household_level = _willingness_level(total_score)

        # 6. 生成整户聚合干预指令（增补取并集，弱化取全集）
        directives = cls._build_directives(scored_members)
        summary_label = cls._build_summary_label(
            scored_members, total_score, household_level, family_resources
        )
        retrieval_keywords = cls._build_retrieval_keywords(directives, other_willingness)

        return {
            "has_survey": True,
            "family_resources": family_resources,
            "member_surveys": scored_members,
            "household_total_score": total_score,
            "household_willingness_level": household_level,
            "other_willingness": other_willingness,
            "summary_label": summary_label,
            "retrieval_keywords": retrieval_keywords,
            "directives": directives,
        }

    @classmethod
    def _parse_structured_member_survey(
        cls, raw: dict[str, Any], idx: int
    ) -> Optional[dict[str, Any]]:
        """解析单个结构化成员问卷行，映射为内部成员意愿记录；无有效内容时返回 None。"""
        name = str(
            raw.get("member_name")
            or raw.get("name")
            or raw.get("role_name")
            or f"成员{idx}"
        ).strip()
        record = cls._new_member_record(name)

        # 如果传入的是 qa_pairs (问答列表) 或 raw_text，先走问答解析
        qa_pairs = raw.get("qa_pairs") or raw.get("questions") or []
        if isinstance(qa_pairs, list) and qa_pairs:
            qa_lines = []
            for qa in qa_pairs:
                if isinstance(qa, dict):
                    q = str(qa.get("question") or qa.get("q") or "").strip()
                    a = str(qa.get("answer") or qa.get("a") or "").strip()
                    if q:
                        qa_lines.append(f"问：{q}")
                    if a:
                        qa_lines.append(f"答：{a}")
            if qa_lines:
                _, parsed_mems, _ = cls._parse_survey_text("\n".join(qa_lines), default_member_name=name)
                if parsed_mems:
                    cls._merge_member_survey(record, parsed_mems[0])

        if raw.get("raw_text"):
            _, parsed_mems, _ = cls._parse_survey_text(
                str(raw["raw_text"]), default_member_name=name
            )
            if parsed_mems:
                cls._merge_member_survey(record, parsed_mems[0])

        # 解析直接结构化字段（支持枚举值或中文文本）
        q1 = str(raw.get("q1_income_way") or raw.get("income_way") or "").strip()
        if q1:
            if q1 in ("FARMING", "在家务农", "务农"):
                record["q1_income_way"] = "FARMING"
            elif q1 in ("MIGRANT_WORK", "外出打工", "外出务工", "务工", "打工"):
                record["q1_income_way"] = "MIGRANT_WORK"
            elif q1 in ("ENTREPRENEURSHIP", "创业", "自主创业"):
                record["q1_income_way"] = "ENTREPRENEURSHIP"
            elif q1 in ("NONE", "都不想", "无"):
                record["q1_income_way"] = "NONE"

        q2 = str(raw.get("q2_farming_type") or raw.get("farming_type") or "").strip()
        if q2:
            if q2 in ("PLANTING", "种植", "种植业"):
                record["q2_farming_type"] = "PLANTING"
            elif q2 in ("BREEDING", "养殖", "养殖业"):
                record["q2_farming_type"] = "BREEDING"
            elif q2 in ("BOTH", "种植和养殖", "种养"):
                record["q2_farming_type"] = "BOTH"

        for k in ("q3_plant_types", "plant_types"):
            val = raw.get(k)
            if val:
                items = [val] if isinstance(val, str) else list(val)
                for it in items:
                    for sub in re.split(r"[、，,/;\s]+", str(it).strip()):
                        if sub and sub not in record["q3_plant_types"]:
                            record["q3_plant_types"].append(sub)

        for k in ("q4_breed_types", "breed_types"):
            val = raw.get(k)
            if val:
                items = [val] if isinstance(val, str) else list(val)
                for it in items:
                    for sub in re.split(r"[、，,/;\s]+", str(it).strip()):
                        if sub and sub not in record["q4_breed_types"]:
                            record["q4_breed_types"].append(sub)

        q5 = raw.get("q5_loan_intent") if "q5_loan_intent" in raw else raw.get("loan_intent")
        if q5 is not None:
            q5_str = str(q5).strip()
            if q5 is True or q5_str in ("WILLING", "愿意", "愿意申请", "需要", "需要，愿意申请免息贷款"):
                record["q5_loan_intent"] = "WILLING"
            elif q5 is False or q5_str in ("NOT_NEEDED", "不需要", "自有资金充足", "不需要，自有资金充足"):
                record["q5_loan_intent"] = "NOT_NEEDED"
            elif q5_str in ("DECLINED", "不愿意"):
                record["q5_loan_intent"] = "DECLINED"

        q6 = str(raw.get("q6_work_location") or raw.get("work_location") or "").strip()
        if q6:
            if q6 in ("NEARBY", "村里/乡镇就近", "村里", "乡镇", "就近"):
                record["q6_work_location"] = "NEARBY"
            elif q6 in ("IN_PROVINCE", "本省内", "省内"):
                record["q6_work_location"] = "IN_PROVINCE"
            elif q6 in ("OUT_PROVINCE", "外省", "省外"):
                record["q6_work_location"] = "OUT_PROVINCE"
            elif q6 in ("UNDECIDED", "没想好"):
                record["q6_work_location"] = "UNDECIDED"

        q7 = raw.get("q7_skill_intent") if "q7_skill_intent" in raw else raw.get("skill_intent")
        if q7 is not None:
            if isinstance(q7, bool):
                record["q7_skill_intent"] = q7
            else:
                q7_str = str(q7).strip()
                if q7_str in ("True", "true", "想学", "愿意", "WILLING"):
                    record["q7_skill_intent"] = True
                elif q7_str in ("False", "false", "不想学", "不愿意", "NONE"):
                    record["q7_skill_intent"] = False

        for k in ("q7_skill_types", "skill_types"):
            val = raw.get(k)
            if val:
                items = [val] if isinstance(val, str) else list(val)
                for it in items:
                    for sub in re.split(r"[、，,/;\s]+", str(it).strip()):
                        if sub and sub not in record["q7_skill_types"]:
                            record["q7_skill_types"].append(sub)
                if record["q7_skill_types"]:
                    record["q7_skill_intent"] = True

        q8 = raw.get("q8_public_job_intent") if "q8_public_job_intent" in raw else raw.get("public_job_intent")
        if q8 is not None:
            if isinstance(q8, bool):
                record["q8_public_job_intent"] = q8
            else:
                q8_str = str(q8).strip()
                if q8_str in ("True", "true", "愿意", "WILLING", "愿意从事村里的公益性岗位"):
                    record["q8_public_job_intent"] = True
                elif q8_str in ("False", "false", "不愿意", "DECLINED"):
                    record["q8_public_job_intent"] = False

        return record

    @staticmethod
    def _new_member_record(name: str) -> dict[str, Any]:
        """创建新的成员意愿记录骨架，统一各字段默认值。"""
        return {
            "member_name": name,
            "matched_member_ref_id": None,
            "matched_role_name": None,
            "q1_income_way": None,
            "q2_farming_type": None,
            "q3_plant_types": [],
            "q4_breed_types": [],
            "q5_loan_intent": None,
            "q6_work_location": None,
            "q7_skill_intent": None,
            "q7_skill_types": [],
            "q8_public_job_intent": None,
            "other_topics": [],
            "score": 0.0,
            "level": "低意愿",
        }

    @classmethod
    def _merge_member_survey(cls, target: dict[str, Any], source: dict[str, Any]) -> None:
        """把同名成员的另一份问卷合并进已有记录，标量取先出现者、列表做并集去重。"""
        for scalar_key in (
            "q1_income_way",
            "q5_loan_intent",
            "q6_work_location",
            "q7_skill_intent",
            "q8_public_job_intent",
        ):
            if source.get(scalar_key) is not None:
                target[scalar_key] = source[scalar_key]
        if source.get("q2_farming_type"):
            if (
                target.get("q2_farming_type")
                and target["q2_farming_type"] != source["q2_farming_type"]
            ):
                target["q2_farming_type"] = "BOTH"
            else:
                target["q2_farming_type"] = source["q2_farming_type"]
        for list_key in ("q3_plant_types", "q4_breed_types", "q7_skill_types", "other_topics"):
            for item in source.get(list_key) or []:
                if item not in target.setdefault(list_key, []):
                    target[list_key].append(item)

    @classmethod
    def _parse_survey_text(
        cls, text: str, default_member_name: str = "家庭成员"
    ) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
        """
        解析平台真实问答样式（真实1.png / 真实2.png）及 Word 模板自然语言样式。
        支持同一文本中包含多个成员分块（如 `- *怀香`、`- *百寿` 或 `【张三】...【李四】...`）。
        """
        resources: dict[str, Any] = {}
        other_willingness = ""

        # 提取家庭资源情况
        for res_label, res_re in _RESOURCE_PATTERNS:
            m_res = res_re.search(text)
            if m_res:
                resources[res_label] = float(m_res.group(1))
        if "没有上述资源" in text:
            resources["没有上述资源"] = True

        members_by_name: dict[str, dict[str, Any]] = {}
        current_name = default_member_name
        last_question = ""

        def get_current_member(name: Optional[str] = None) -> dict[str, Any]:
            """读取/切换当前正在解析的成员姓名，供问答段落与成员记录关联使用。"""
            nonlocal current_name
            if name:
                current_name = name
            return members_by_name.setdefault(
                current_name, cls._new_member_record(current_name)
            )

        # 预处理总结性/叙述性多成员段落：剥离行首“意愿等级:无。”等前缀，并按分号拆分为逐成员子行，
        # 避免同一行中多个成员（如“农户刘检发…；为了增加家庭收入，农户刘天盛…；为了增加家庭收入，农户周亲…”）被揉成同一人。
        expanded_lines: list[str] = []
        for raw_line in text.splitlines():
            ln = raw_line.strip()
            if not ln:
                continue
            ln = re.sub(r"^意愿等级\s*[：:]\s*(?:高|中|低|无|暂无|未评定)?[。；;，,\s]*", "", ln).strip()
            if not ln:
                continue
            if re.search(r"[；;]", ln) and (
                ln.count("为了增加家庭收入") >= 2
                or len(re.findall(r"(?:农户)?[\u4e00-\u9fa5\*]{2,4}更倾向于", ln)) >= 2
            ):
                for seg in re.split(r"[；;]+", ln):
                    if seg.strip():
                        expanded_lines.append(seg.strip())
            else:
                expanded_lines.append(ln)

        for raw_line in expanded_lines:
            line = raw_line.strip()
            if not line or re.fullmatch(
                r"[【\[\s]*(?:农户)?(?:发展|帮扶)?(?:意愿|意向)(?:调研|调查)?(?:问卷|登记表|登记|表|记录)[】\]\s]*",
                line,
            ):
                continue

            # 兼容 Markdown 管道表行（如 "| 农户意见 | 愿意养殖鸡、鸭、鹅家畜 |"）
            if line.startswith("|") and line.endswith("|") and line.count("|") >= 3:
                cells = [c.strip() for c in line.strip("|").split("|")]
                if all(re.fullmatch(r"[-:\s]+", c) for c in cells if c):
                    continue
                if len(cells) >= 2 and cells[0] and cells[1]:
                    line = f"{cells[0]}：{cells[1]}"

            # 识别成员分组标题行，例如: "[-] *怀香"、"[-] *百寿"、"【张三】"、"成员：李四"
            m_header = re.match(
                r"^(?:[-—⊞⊟□■]+\s*)?(?:成员\d*\s*[：:]\s*)?"
                r"(\*[A-Za-z0-9\u4e00-\u9fa5]{1,8}|【[\*A-Za-z0-9\u4e00-\u9fa5]{1,8}】)\s*[-—]*$",
                line,
            )
            if m_header:
                clean_name = m_header.group(1).strip("【】 ")
                get_current_member(clean_name)
                last_question = ""
                continue

            # 识别 "问：..." / "答：..."
            m_q = re.match(r"^(?:问|Q\d*)\s*[：:\s]\s*(.+)$", line)
            if m_q:
                last_question = m_q.group(1).strip()
                continue

            m_a = re.match(r"^(?:答|A\d*)\s*[：:\s]\s*(.+)$", line)
            if m_a:
                ans = m_a.group(1).strip()
                # 如果上一问是“家庭资源情况”或“其他发展意愿”，做户级归档
                if "家庭资源情况" in last_question:
                    for res_label, res_re in _RESOURCE_PATTERNS:
                        mr = res_re.search(ans)
                        if mr:
                            resources[res_label] = float(mr.group(1))
                    last_question = ""
                    continue
                if "其他发展意愿" in last_question:
                    other_willingness = ans
                    last_question = ""
                    continue

                # 当上一问是第1题且已有当前成员回答过第1题（未写显式成员分隔标题时），自动开启新成员分块
                if "为了增加" in last_question and "收入" in last_question:
                    cur = members_by_name.get(current_name)
                    if cur and cur.get("q1_income_way") is not None and current_name == default_member_name:
                        get_current_member(f"家庭成员{len(members_by_name) + 1}")

                cls._apply_qa_or_sentence(
                    get_current_member(), question=last_question, answer=ans
                )
                continue

            # 非标准问答行（如平台单句展示："【姓名】更希望通过..." 或 "农户意见：愿意养殖鸡、鸭、鹅家畜"）
            m_other = re.match(r"^其他发展意愿\s*[：:]\s*(.+)$", line)
            if m_other:
                other_willingness = m_other.group(1).strip()
                cls._apply_qa_or_sentence(get_current_member(), question="其他发展意愿", answer=other_willingness)
                continue

            m_opinion = re.match(
                r"^(?:农户意见|帮扶意见|农户意愿|农户意向|发展意向|帮扶意向|帮扶需求|产业意向|养殖意向|种植意向|就业意向|技能意向|贷款意向)\s*[：:]\s*(.+)$",
                line,
            )
            if m_opinion:
                opinion_label = line.split("：", 1)[0].split(":", 1)[0].strip()
                opinion_body = m_opinion.group(1).strip()
                if opinion_body and opinion_body not in ("无", "暂无", "没有"):
                    if not other_willingness:
                        other_willingness = opinion_body
                    cls._apply_qa_or_sentence(
                        get_current_member(),
                        question=opinion_label,
                        answer=opinion_body,
                    )
                continue

            # 检测句子中是否自带显式主语姓名
            inline_name = cls._extract_inline_member_name(line)
            target_mem = get_current_member(inline_name) if inline_name else get_current_member()
            cls._apply_qa_or_sentence(target_mem, question=last_question, answer=line)

        return resources, list(members_by_name.values()), other_willingness

    @staticmethod
    def _extract_inline_member_name(line: str) -> Optional[str]:
        """从文本行首识别“针对种植/养殖需求，某某希望……”“为了增加家庭收入，农户某某更倾向于……”这类内联成员姓名。"""
        patterns = (
            r"^(?:为了增加家庭收入[，,]?\s*)?(?:农户)?【?(\*[\u4e00-\u9fa5]{1,6}|[\u4e00-\u9fa5]{2,4})】?更倾向于",
            r"^(?:针对(?:种植|养殖)需求，)?【?(\*[\u4e00-\u9fa5]{1,6}|[\u4e00-\u9fa5]{2,4})】?更(?:希望通过|倾向于开展)",
            r"^针对(?:种植|养殖)需求，【?(\*[\u4e00-\u9fa5]{1,6}|[\u4e00-\u9fa5]{2,4})】?计划具体(?:种植|养殖)",
            r"^【?(\*[\u4e00-\u9fa5]{1,6}|[\u4e00-\u9fa5]{2,4})】?选择外出打工，倾向于在",
            r"^为更好地开展打工相关工作，【?(\*[\u4e00-\u9fa5]{1,6}|[\u4e00-\u9fa5]{2,4})】?(?:想学|不想学)技能",
            r"^【?(\*[\u4e00-\u9fa5]{1,6}|[\u4e00-\u9fa5]{2,4})】?(?:愿意|不愿意)从事村里的公益性岗位",
            r"^【?(\*[\u4e00-\u9fa5]{1,6}|[\u4e00-\u9fa5]{2,4})】?不想通过上述方式增加家庭收入",
        )
        stop_words = {"家庭成员", "本人", "该户", "这户", "农户", "对于种植", "对于养殖"}
        for pat in patterns:
            m = re.search(pat, line)
            if m:
                cand = m.group(1).strip("【】 ")
                if cand not in stop_words:
                    return cand
        return None

    @classmethod
    def _apply_qa_or_sentence(
        cls, mem: dict[str, Any], *, question: str, answer: str
    ) -> None:
        """把问答对或自然语句写入成员意愿字段，统一识别收入方式、贷款意愿、种养品种等维度。"""
        q = question.strip()
        a = answer.strip()
        combined = f"{q} {a}"

        # Q1: 增收方式 (在家务农 / 创业 / 外出打工 / 都不想)
        if re.search(r"更(?:希望通过|倾向于)【?在家务农】?|参与(?:种植|养殖)产业|^在家务农$", a) or (
            "为了增加" in q and "在家务农" in a and "不想" not in a
        ):
            mem["q1_income_way"] = "FARMING"
        elif re.search(r"更(?:希望通过|倾向于)【?(?:外出打工|外出务工)】?|选择外出打工|^外出(?:打工|务工)$", a) or (
            "为了增加" in q and ("外出打工" in a or "外出务工" in a) and "不想" not in a
        ):
            mem["q1_income_way"] = "MIGRANT_WORK"
        elif re.search(r"更(?:希望通过|倾向于)【?(?:自主)?创业】?|^创业$", a) or (
            "为了增加" in q and "创业" in a and "不想" not in a
        ):
            mem["q1_income_way"] = "ENTREPRENEURSHIP"
        elif "不想通过上述方式增加家庭收入" in a or (
            "为了增加" in q and ("都不想" in a or "不想" in a)
        ):
            mem["q1_income_way"] = "NONE"

        # Q2: 种植 vs 养殖
        if re.search(r"更倾向于开展【?种植】?项目|参与种植产业|^种植(?:业)?$", a) or (
            "搞点种植，还是养殖" in q and "种植" in a and "养殖" not in a
        ):
            mem["q2_farming_type"] = (
                "BOTH" if mem["q2_farming_type"] == "BREEDING" else "PLANTING"
            )
        elif re.search(r"更倾向于开展【?养殖】?项目|参与养殖产业|^养殖(?:业)?$", a) or (
            "搞点种植，还是养殖" in q and "养殖" in a and "种植" not in a
        ):
            mem["q2_farming_type"] = (
                "BOTH" if mem["q2_farming_type"] == "PLANTING" else "BREEDING"
            )

        # Q3: 具体种植品类 (兼容标准模板、总结性叙述“具体倾向种植稻谷/水果”、农户意见及自由表述)
        clauses = [c.strip() for c in re.split(r"[；;。！？!?]+", a) if c.strip()] or [a]
        for clause in clauses:
            if "启动资金" in clause or "小额贷款" in clause:
                continue
            if re.search(r"(?:不想|不愿|不愿意|不打算|无|没有|暂不|不准备)[^，,]{0,6}(?:种植|种地|种粮|种菜|种田)", clause):
                continue
            m_plant = re.search(
                r"(?:具体倾向种植|倾向种植|计划具体种植|具体种植|明确种植|打算种植|准备种植|想种植|愿意种植|意愿种植|计划种|打算种|准备种|想种|愿意种|发展)(?:点|些|一些|几亩)?\s*"
                r"(?:[（(【]([^）)】]+)[）)】]|([\u4e00-\u9fa5A-Za-z0-9、/和与及]+?)(?:[，,。；;]|$))",
                clause,
            )
            if m_plant and ("种" in m_plant.group(0) or "种植" in q):
                cand_txt = (m_plant.group(1) or m_plant.group(2) or "").strip()
                if cand_txt and not re.search(r"^(?:产业|需要|不需要|启动资金)", cand_txt) and (
                    not re.search(r"养殖|鸡|鸭|鹅|猪|牛|羊|家禽|家畜|畜禽|水产|蜜蜂", cand_txt)
                    or re.search(
                        r"水稻|稻谷|油茶|茶叶|蔬菜|中药材|水果|果树|脐橙|蜜柚|油菜|食用菌|玉米|红薯|烟叶|花生|大豆|莲|林果",
                        cand_txt,
                    )
                ):
                    cls._add_subtypes(mem["q3_plant_types"], cand_txt)
                    mem["q2_farming_type"] = (
                        "BOTH" if mem["q2_farming_type"] == "BREEDING" else "PLANTING"
                    )
            elif re.search(r"(?:愿意|想|打算|准备|计划|参与)[^，,]{0,6}(?:种植|种地|种粮|发展种植业)", clause):
                mem["q2_farming_type"] = (
                    "BOTH" if mem["q2_farming_type"] == "BREEDING" else "PLANTING"
                )
        if not mem["q3_plant_types"] and (
            "种植补助" in q
            or "具体种点什么" in q
            or "种植意向" in q
            or ("种植" in q and any(w in q for w in ("什么", "品种", "作物", "品类", "意向", "意愿")))
        ) and not re.search(r"^(?:无|没有|暂无|不想|不愿|不愿意|否)$", a):
            cleaned = re.sub(r"^(?:具体倾向种植|倾向种植|计划具体种植|具体种植|明确种植|打算种植|想种|愿意种|种)\s*", "", a).strip("。；; ")
            cls._add_subtypes(mem["q3_plant_types"], cleaned)
            mem["q2_farming_type"] = (
                "BOTH" if mem["q2_farming_type"] == "BREEDING" else "PLANTING"
            )

        # Q4: 具体养殖品类 (兼容标准模板、总结性叙述“具体倾向养殖鸡鸭鹅”、农户意见及自由表述)
        for clause in clauses:
            if "启动资金" in clause or "小额贷款" in clause:
                continue
            if re.search(r"(?:不想|不愿|不愿意|不打算|无|没有|暂不|不准备)[^，,]{0,6}(?:养殖|养鸡|养鸭|养鹅|养猪|养牛|养羊|畜禽|家禽|家畜)", clause):
                continue
            m_breed = re.search(
                r"(?:具体倾向养殖|倾向养殖|计划具体养殖|具体养殖|明确养殖|打算养殖|准备养殖|想养殖|愿意养殖|意愿养殖|愿意搞养殖|愿意从事养殖|计划养|打算养|准备养|想养|愿意养)(?:点|些|一些|几头|几只|几箱|几亩)?\s*"
                r"(?:[（(【]([^）)】]+)[）)】]|([\u4e00-\u9fa5A-Za-z0-9、/和与及等]+?)(?:[，,。；;]|$))",
                clause,
            )
            if m_breed:
                cand_txt = (m_breed.group(1) or m_breed.group(2) or "").strip()
                if cand_txt and not re.search(r"^(?:产业|需要|不需要|启动资金)", cand_txt):
                    cls._add_subtypes(mem["q4_breed_types"], cand_txt)
                mem["q2_farming_type"] = (
                    "BOTH" if mem["q2_farming_type"] == "PLANTING" else "BREEDING"
                )
            elif re.search(r"(?:愿意|想|打算|准备|计划|希望|参与)[^，,]{0,6}(?:养殖|畜禽|家禽|家畜)", clause):
                mem["q2_farming_type"] = (
                    "BOTH" if mem["q2_farming_type"] == "PLANTING" else "BREEDING"
                )
                # 兜底抓取同句中的具体禽畜品类词
                for b_canonical, b_syns in BREED_SUBTYPE_SYNONYMS.items():
                    if any(syn in clause for syn in b_syns if len(syn) >= 2 or syn in ("鸡", "鸭", "鹅", "猪", "牛", "羊", "兔")):
                        if b_canonical not in mem["q4_breed_types"]:
                            mem["q4_breed_types"].append(b_canonical)
        if not mem["q4_breed_types"] and (
            "养殖补助" in q
            or "具体养点什么" in q
            or "养殖意向" in q
            or ("养殖" in q and any(w in q for w in ("什么", "品种", "家畜", "家禽", "品类", "意向", "意愿")))
        ) and not re.search(r"^(?:无|没有|暂无|不想|不愿|不愿意|否)$", a):
            cleaned = re.sub(r"^(?:具体倾向养殖|倾向养殖|计划具体养殖|具体养殖|明确养殖|打算养殖|想养|愿意养|养)\s*", "", a).strip("。；; ")
            cls._add_subtypes(mem["q4_breed_types"], cleaned)
            mem["q2_farming_type"] = (
                "BOTH" if mem["q2_farming_type"] == "PLANTING" else "BREEDING"
            )

        # Q5: 启动资金与免息小额贷款意愿（兼容“发展种植需要启动资金”与“发展种植不需要启动资金”）
        if "启动资金" in combined or "免息小额贷款" in combined or "小额贷款" in combined:
            if re.search(r"(?:不需要|无需|不缺)(?:启动资金)?|自有资金充足", a):
                mem["q5_loan_intent"] = "NOT_NEEDED"
            elif re.search(r"不愿意(?:申请)?", a):
                mem["q5_loan_intent"] = "DECLINED"
            elif re.search(r"愿意申请|需要启动资金|需要.*贷款|需要.*愿意|愿意", a):
                mem["q5_loan_intent"] = "WILLING"

        # Q6: 外出打工地点倾向（兼容“具体倾向省外打工/省内打工/就近打工”）
        if (
            "倾向在哪里打工" in q
            or ("倾向于在" in a and ("务工" in a or "打工" in a))
            or re.search(r"(?:具体)?倾向(?:于)?(?:在)?(?:村里|乡镇|就近|县内|本省内|省内|外省|省外)(?:地区)?(?:打工|务工)", a)
        ):
            if any(w in a for w in ("村里", "乡镇", "就近", "县内")):
                mem["q6_work_location"] = "NEARBY"
            elif "本省内" in a or "省内" in a:
                mem["q6_work_location"] = "IN_PROVINCE"
            elif "外省" in a or "省外" in a:
                mem["q6_work_location"] = "OUT_PROVINCE"
            elif "没想好" in a:
                mem["q6_work_location"] = "UNDECIDED"

        # Q7: 技能学习意向（兼容“想学点电焊技能”等任意开放技能词）
        if "想学点什么技能" in q or "开展打工相关工作" in a or "技能" in combined or "手艺" in combined:
            if "不想学" in a or "不愿学" in a:
                mem["q7_skill_intent"] = False
            elif "想学" in a or ("想学点什么技能" in q and a not in ("不想", "不愿意", "无")):
                mem["q7_skill_intent"] = True
                m_skill = re.search(
                    r"(?:具体想学习|想学点|想学习|想学一门|想学)【?([\u4e00-\u9fa5A-Za-z0-9、，,/]+?)】?(?:技能|技术|手艺|[。；;]|$)",
                    a,
                )
                if m_skill:
                    sk_raw = m_skill.group(1).strip()
                    if sk_raw and sk_raw not in ("点", "些", "一些", "什么", "一门"):
                        cls._add_subtypes(mem["q7_skill_types"], sk_raw)
                if not mem["q7_skill_types"]:
                    for sk in ("烹饪", "电焊", "家政", "电商", "汽修", "厨师", "焊工", "电工", "育婴", "护理", "叉车", "挖掘机"):
                        if sk in a and sk not in mem["q7_skill_types"]:
                            mem["q7_skill_types"].append(sk)

        # Q8: 公益性岗位意愿
        if "公益性岗位" in combined or "护林员" in combined or "保洁员" in combined:
            if "不愿意" in a or a in ("否", "不想"):
                mem["q8_public_job_intent"] = False
            elif "愿意" in a or a in ("是", "想干"):
                mem["q8_public_job_intent"] = True

    @staticmethod
    def _add_subtypes(target_list: list[str], raw_val: str) -> None:
        """把“粮油作物（水稻、油菜）”或“鸡、鸭、鹅家畜”这类带子类/尾缀的选项拆分为具体品类追加到目标列表。"""
        cleaned = re.sub(r"对应县级帮扶工具箱.*?选项内容|项目|补助|补贴|等", "、", raw_val)
        for part in re.split(r"[、，,/;；\s和与及（）()【】]+", cleaned):
            item = part.strip("。 ")
            if not item or item in ("无", "其他", "一些", "点"):
                continue
            # 拆分无分隔符粘连尾缀（如“鹅家畜”→“鹅”+“家畜”、“鸡鸭鹅家禽”→“鸡/鸭/鹅/家禽”）
            m_tail = re.match(r"^(.+?)(家畜|家禽|畜禽|牲畜|水产|农作物|作物)$", item)
            pieces: list[str] = []
            if m_tail and m_tail.group(1):
                head, tail = m_tail.group(1).strip(), m_tail.group(2).strip()
                if head:
                    pieces.append(head)
                if tail in ("家畜", "家禽", "畜禽", "水产"):
                    pieces.append(tail)
            else:
                pieces.append(item)
            for piece in pieces:
                # 拆分连续单字家禽/家畜串（如“鸡鸭鹅”→["鸡", "鸭", "鹅"]）
                if len(piece) >= 2 and all(ch in "鸡鸭鹅猪牛羊兔鱼" for ch in piece):
                    for ch in piece:
                        if ch not in target_list:
                            target_list.append(ch)
                elif piece and piece not in ("无", "其他", "农作物", "作物") and piece not in target_list:
                    target_list.append(piece)

    @staticmethod
    def _link_household_member(
        survey_member_name: str,
        household_members: list[dict[str, Any]],
        idx: int,
    ) -> tuple[Optional[str], Optional[str]]:
        """把问卷成员与家庭档案成员按姓名/序号对齐，返回匹配到的成员引用与姓名。"""
        if not household_members:
            return None, None
        clean = survey_member_name.lstrip("*").strip()
        for hm in household_members:
            role = str(hm.get("role_name") or "").strip()
            ref_id = hm.get("member_ref_id")
            if not role:
                continue
            if survey_member_name == role or (clean and (clean in role or role in clean)):
                return ref_id, role
        if len(household_members) == 1 and idx == 1:
            return household_members[0].get("member_ref_id"), household_members[0].get("role_name")
        return None, None

    @staticmethod
    def _has_meaningful_answers(mem: dict[str, Any]) -> bool:
        """判断该成员是否填写了任意有效意愿答案，用于过滤空白问卷。"""
        return any(
            [
                mem.get("q1_income_way") is not None,
                mem.get("q2_farming_type") is not None,
                bool(mem.get("q3_plant_types")),
                bool(mem.get("q4_breed_types")),
                mem.get("q5_loan_intent") is not None,
                mem.get("q6_work_location") is not None,
                mem.get("q7_skill_intent") is not None,
                mem.get("q8_public_job_intent") is not None,
                bool(mem.get("other_topics")),
            ]
        )

    @staticmethod
    def _score_member_survey(mem: dict[str, Any]) -> None:
        """
        严格依据《农户发展意愿调研问卷》评分说明计算个人得分（支持同人多项意愿叠加，上限11分）：
        - Q1 基础意愿分：创业(4分)、在家务农(3分)、外出打工(2分)、都不想(0分)
        - Q3/Q4 产业细化选择分：明确种植或养殖品类(3分)
        - Q5 启动资金贷款意愿：需要且愿意申请免息贷款(3分)、不需要/自有资金充足(1分)
        - Q6 外出务工地区倾向：村里/乡镇就近/本省内/外省(2分)、没想好(1分)
        - Q7 技能学习意向：想学(2分)、不想学(0分)
        - Q8 公益性岗位意愿：愿意(2分)、不愿意(0分)
        """
        if mem["q1_income_way"] is None:
            if mem["q2_farming_type"] or mem["q3_plant_types"] or mem["q4_breed_types"]:
                mem["q1_income_way"] = "FARMING"
            elif mem["q6_work_location"] or mem["q7_skill_intent"] is not None:
                mem["q1_income_way"] = "MIGRANT_WORK"

        q1_map = {
            "ENTREPRENEURSHIP": 4.0,
            "FARMING": 3.0,
            "MIGRANT_WORK": 2.0,
            "NONE": 0.0,
        }
        s_q1 = q1_map.get(mem["q1_income_way"] or "", 0.0)
        s_q34 = 3.0 if (mem["q3_plant_types"] or mem["q4_breed_types"]) else 0.0
        s_q5 = (
            3.0
            if mem["q5_loan_intent"] == "WILLING"
            else (1.0 if mem["q5_loan_intent"] == "NOT_NEEDED" else 0.0)
        )
        s_q6 = (
            2.0
            if mem["q6_work_location"] in ("NEARBY", "IN_PROVINCE", "OUT_PROVINCE")
            else (1.0 if mem["q6_work_location"] == "UNDECIDED" else 0.0)
        )
        s_q7 = 2.0 if mem["q7_skill_intent"] is True else 0.0
        s_q8 = 2.0 if mem["q8_public_job_intent"] is True else 0.0

        total = min(11.0, s_q1 + s_q34 + s_q5 + s_q6 + s_q7 + s_q8)
        mem["score"] = total
        mem["level"] = _willingness_level(total)

    @staticmethod
    def _build_directives(members: list[dict[str, Any]]) -> dict[str, Any]:
        """根据成员意愿汇总生成匹配指令：是否补充种植/养殖、是否非农就业或创业等。"""
        has_planting = False
        has_breeding = False
        has_non_farming_work_or_biz = False
        plant_subtypes: list[str] = []
        breed_subtypes: list[str] = []
        skill_types: list[str] = []
        supplement_skill = False
        supplement_public_job = False
        prefer_micro_loan = False
        prefer_entrepreneurship = False
        work_locations: list[str] = []
        other_topics: list[str] = []

        for m in members:
            q1 = m.get("q1_income_way")
            q2 = m.get("q2_farming_type")
            p_types = m.get("q3_plant_types") or []
            b_types = m.get("q4_breed_types") or []

            if q1 in ("MIGRANT_WORK", "ENTREPRENEURSHIP"):
                has_non_farming_work_or_biz = True
            if q1 == "ENTREPRENEURSHIP":
                prefer_entrepreneurship = True

            if q2 in ("PLANTING", "BOTH") or p_types:
                has_planting = True
                for pt in p_types:
                    if pt not in plant_subtypes:
                        plant_subtypes.append(pt)

            if q2 in ("BREEDING", "BOTH") or b_types:
                has_breeding = True
                for bt in b_types:
                    if bt not in breed_subtypes:
                        breed_subtypes.append(bt)

            if m.get("q5_loan_intent") == "WILLING":
                prefer_micro_loan = True

            if m.get("q6_work_location") and m["q6_work_location"] not in work_locations:
                work_locations.append(m["q6_work_location"])

            if m.get("q7_skill_intent") is True or m.get("q7_skill_types"):
                supplement_skill = True
                for st in m.get("q7_skill_types") or []:
                    if st not in skill_types:
                        skill_types.append(st)

            if m.get("q8_public_job_intent") is True:
                supplement_public_job = True

            for ot in m.get("other_topics") or []:
                ot_clean = str(ot or "").strip()
                if ot_clean and ot_clean not in other_topics:
                    other_topics.append(ot_clean)

        # 核心规则1：若个人意向为创业/外出务工，且户内没有任何成员表达种植意向，则弱化种植业政策
        suppress_planting = bool(has_non_farming_work_or_biz and not has_planting)
        # 核心规则2（跨方向互斥抑制）：若农户明确仅表达养殖意向（无种植意向），则抑制无关农作物种植政策；
        # 反之若农户明确仅表达种植意向（无养殖意向），则抑制无关养殖政策。
        suppress_unrelated_planting = bool((has_breeding or has_non_farming_work_or_biz) and not has_planting)
        suppress_unrelated_breeding = bool((has_planting or has_non_farming_work_or_biz) and not has_breeding)

        return {
            "suppress_planting": suppress_planting,
            "suppress_unrelated_planting": suppress_unrelated_planting,
            "suppress_unrelated_breeding": suppress_unrelated_breeding,
            "supplement_planting": has_planting,
            "target_plant_subtypes": plant_subtypes,
            "expanded_plant_terms": _expand_plant_terms(plant_subtypes),
            "supplement_breeding": has_breeding,
            "target_breed_subtypes": breed_subtypes,
            "expanded_breed_terms": _expand_breed_terms(breed_subtypes),
            "supplement_skill": supplement_skill,
            "target_skill_types": skill_types,
            "supplement_public_job": supplement_public_job,
            "prefer_micro_loan": prefer_micro_loan,
            "prefer_entrepreneurship": prefer_entrepreneurship,
            "work_location_hints": work_locations,
            "target_other_topics": other_topics,
        }

    @staticmethod
    def _build_summary_label(
        members: list[dict[str, Any]],
        total_score: float,
        household_level: str,
        family_resources: dict[str, Any],
    ) -> str:
        """生成调研画像的中文摘要标签，供前端与匹配归因展示。"""
        m_descs: list[str] = []
        q1_labels = {
            "FARMING": "务农",
            "MIGRANT_WORK": "外出务工",
            "ENTREPRENEURSHIP": "创业",
            "NONE": "无增收意向",
        }
        for m in members:
            tags: list[str] = []
            q1 = m.get("q1_income_way")
            if q1 in q1_labels:
                tags.append(q1_labels[q1])
            if m.get("q3_plant_types"):
                tags.append(f"种植{'/'.join(m['q3_plant_types'])}")
            elif m.get("q2_farming_type") in ("PLANTING", "BOTH"):
                tags.append("种植")
            if m.get("q4_breed_types"):
                tags.append(f"养殖{'/'.join(m['q4_breed_types'])}")
            elif m.get("q2_farming_type") in ("BREEDING", "BOTH"):
                tags.append("养殖")
            if m.get("q7_skill_intent") is True:
                sk = f"学技能({'/'.join(m['q7_skill_types'])})" if m.get("q7_skill_types") else "学技能"
                tags.append(sk)
            if m.get("q8_public_job_intent") is True:
                tags.append("公益岗")
            if m.get("q5_loan_intent") == "WILLING":
                tags.append("愿申免息贷")
            if m.get("other_topics"):
                tags.append(f"意向({'/'.join(m['other_topics'][:3])})")
            tag_str = "+".join(tags) if tags else "已填报"
            score_val = int(m["score"]) if float(m["score"]).is_integer() else m["score"]
            m_descs.append(f"{m['member_name']}({tag_str}·{score_val}分)")

        total_disp = int(total_score) if float(total_score).is_integer() else total_score
        res_part = ""
        if family_resources.get("耕地面积"):
            res_part = f"问卷登记耕地{family_resources['耕地面积']}亩，"
        return f"发展意愿：{res_part}{'、'.join(m_descs)}，整户{total_disp}分({household_level})"

    @staticmethod
    def _build_retrieval_keywords(
        directives: dict[str, Any], other_willingness: str
    ) -> list[str]:
        """把匹配指令转换为检索关键词，用于政策召回时按意愿增补。"""
        kws: list[str] = []
        if directives["supplement_planting"]:
            kws.extend(["产业帮扶", "种植业", "种植补助", "产业奖补"])
            kws.extend(directives["expanded_plant_terms"][:6])
        if directives["supplement_breeding"]:
            kws.extend(["产业帮扶", "养殖业", "养殖补助", "产业奖补"])
            kws.extend(directives["expanded_breed_terms"][:6])
        if directives["supplement_skill"]:
            kws.extend(["就业帮扶", "技能培训", "就业技能培训补贴", "职业技能培训", "职业技能鉴定"])
            kws.extend(directives["target_skill_types"][:4])
        if directives["supplement_public_job"]:
            kws.extend(["公益岗位帮扶", "公益性岗位", "护林员", "保洁员", "公益性岗位安置"])
        if directives["prefer_micro_loan"]:
            kws.extend(["金融帮扶", "小额信贷", "贴息"])
        if directives["prefer_entrepreneurship"]:
            kws.extend(["就业帮扶", "创业", "一次性创业补贴", "创业奖补", "创业培训"])
        for ot in directives.get("target_other_topics") or []:
            if ot and ot not in kws:
                kws.append(ot)
        if other_willingness and other_willingness not in ("无", "没有", "暂无"):
            kws.append(other_willingness[:24])
        return list(dict.fromkeys(kws))

    @classmethod
    def merge_llm_survey_intent(
        cls,
        existing_profile: Optional[dict[str, Any]],
        llm_survey_intent: Optional[dict[str, Any]],
        *,
        household_members: Optional[list[dict[str, Any]]] = None,
        extra_future_hints: Optional[list[str]] = None,
    ) -> dict[str, Any]:
        """把大模型动态抽取的开放式发展意愿（不依赖固定问答模板）安全合并进 survey_profile。

        中文说明：当外部系统或对话传入的农户发展意愿问卷仅沿用大体框架、措辞/题目与模板不一致时，
        通过大模型读取并抽取具体种植作物、养殖家畜、技能培训、公益岗、小额贷款、创业及其他未来方向，
        与确定性解析结果合并生成完整的 survey_profile、directives 与 retrieval_keywords。
        """
        base = existing_profile if isinstance(existing_profile, dict) else cls.empty_profile()
        intent = llm_survey_intent if isinstance(llm_survey_intent, dict) else {}
        if not intent:
            return base

        def _clean_str_list(raw_val: Any) -> list[str]:
            """将字符串或列表清洗为去重后的非空短语列表。"""
            if not raw_val:
                return []
            raw_items = [raw_val] if isinstance(raw_val, str) else (list(raw_val) if isinstance(raw_val, list) else [])
            out: list[str] = []
            for it in raw_items:
                for sub in re.split(r"[、，,/;；]+", str(it or "").strip()):
                    s = sub.strip("【】（）()。 ")
                    if s and s not in ("无", "没有", "暂无", "其他", "不详") and s not in out:
                        out.append(s[:24])
            return out

        top_plants = _clean_str_list(intent.get("planting_items") or intent.get("plant_types"))
        top_breeds = _clean_str_list(intent.get("breeding_items") or intent.get("breed_types"))
        top_skills = _clean_str_list(intent.get("skill_topics") or intent.get("skill_types"))
        top_others = _clean_str_list(intent.get("other_future_topics") or intent.get("other_topics"))
        top_work_locs = _clean_str_list(intent.get("work_location_hints"))
        top_public_job = intent.get("public_job_intent")
        top_loan = intent.get("loan_intent")
        top_ent = intent.get("entrepreneurship_intent")
        top_suppress = intent.get("suppress_planting")
        raw_mem_intents = intent.get("member_intents") if isinstance(intent.get("member_intents"), list) else []

        has_any_signal = bool(
            intent.get("has_willingness") is True
            or top_plants
            or top_breeds
            or top_skills
            or top_others
            or top_public_job is True
            or top_loan is True
            or top_ent is True
            or top_suppress is True
            or raw_mem_intents
        )
        if not has_any_signal:
            return base

        hh_members = household_members or []
        member_records = [dict(m) for m in (base.get("member_surveys") or [])]
        for mr in member_records:
            mr.setdefault("other_topics", [])
        by_name = {m.get("member_name"): m for m in member_records if m.get("member_name")}

        def _norm_income_way(raw_w: Any) -> Optional[str]:
            """把模型输出的增收方式文本归一为标准枚举。"""
            w = str(raw_w or "").strip().upper()
            if w in ("FARMING", "在家务农", "务农"):
                return "FARMING"
            if w in ("MIGRANT_WORK", "外出打工", "外出务工", "务工", "打工"):
                return "MIGRANT_WORK"
            if w in ("ENTREPRENEURSHIP", "创业", "自主创业"):
                return "ENTREPRENEURSHIP"
            if w in ("NONE", "都不想", "无"):
                return "NONE"
            return None

        def _norm_work_loc(raw_l: Any) -> Optional[str]:
            """把务工地点倾向归一为标准枚举。"""
            s = str(raw_l or "").strip().upper()
            if s in ("NEARBY", "就近", "村里", "乡镇", "村里/乡镇就近"):
                return "NEARBY"
            if s in ("IN_PROVINCE", "省内", "本省内"):
                return "IN_PROVINCE"
            if s in ("OUT_PROVINCE", "省外", "外省"):
                return "OUT_PROVINCE"
            if s in ("UNDECIDED", "没想好"):
                return "UNDECIDED"
            return None

        def _find_or_create_member(m_name: str) -> dict[str, Any]:
            """按姓名或包含关系复用已有成员意愿记录，未命中时新建。"""
            clean = (m_name or "").strip() or "家庭成员"
            if clean in by_name:
                return by_name[clean]
            bare = clean.lstrip("*").split("（")[0].strip()
            for k, rec in by_name.items():
                kb = str(k or "").lstrip("*").split("（")[0].strip()
                if bare and kb and (bare in kb or kb in bare):
                    return rec
            rec = cls._new_member_record(clean)
            member_records.append(rec)
            by_name[clean] = rec
            return rec

        for mi in raw_mem_intents:
            if not isinstance(mi, dict):
                continue
            m_name = str(mi.get("member") or mi.get("member_name") or "").strip() or (
                hh_members[0].get("role_name") if len(hh_members) == 1 else "家庭成员"
            )
            rec = _find_or_create_member(m_name)
            inc_way = _norm_income_way(mi.get("income_way"))
            if inc_way and not rec.get("q1_income_way"):
                rec["q1_income_way"] = inc_way
            m_plants = _clean_str_list(mi.get("planting_items"))
            m_breeds = _clean_str_list(mi.get("breeding_items"))
            m_skills = _clean_str_list(mi.get("skill_topics"))
            m_others = _clean_str_list(mi.get("other_topics") or mi.get("other_future_topics"))
            for pt in m_plants:
                if pt not in rec["q3_plant_types"]:
                    rec["q3_plant_types"].append(pt)
            for bt in m_breeds:
                if bt not in rec["q4_breed_types"]:
                    rec["q4_breed_types"].append(bt)
            if m_plants and m_breeds:
                rec["q2_farming_type"] = "BOTH"
            elif m_plants:
                rec["q2_farming_type"] = "BOTH" if rec.get("q2_farming_type") == "BREEDING" else "PLANTING"
            elif m_breeds:
                rec["q2_farming_type"] = "BOTH" if rec.get("q2_farming_type") == "PLANTING" else "BREEDING"
            if m_skills:
                rec["q7_skill_intent"] = True
                for sk in m_skills:
                    if sk not in rec["q7_skill_types"]:
                        rec["q7_skill_types"].append(sk)
            if mi.get("public_job_intent") is True:
                rec["q8_public_job_intent"] = True
            if mi.get("loan_intent") is True:
                rec["q5_loan_intent"] = "WILLING"
            if mi.get("entrepreneurship_intent") is True and not rec.get("q1_income_way"):
                rec["q1_income_way"] = "ENTREPRENEURSHIP"
            wloc = _norm_work_loc(mi.get("work_location"))
            if wloc and not rec.get("q6_work_location"):
                rec["q6_work_location"] = wloc
            for ot in m_others:
                if ot not in rec.setdefault("other_topics", []):
                    rec["other_topics"].append(ot)

        # 将顶层聚合意向同步落位到成员记录（覆盖自由问卷未分成员书写的情形）
        has_top_unassigned = bool(
            top_plants or top_breeds or top_skills or top_others
            or top_public_job is True or top_loan is True or top_ent is True or top_work_locs
        )
        if has_top_unassigned:
            default_holder = (
                member_records[0]
                if member_records
                else _find_or_create_member(
                    str(hh_members[0].get("role_name")) if len(hh_members) == 1 and hh_members[0].get("role_name") else "本户"
                )
            )
            for pt in top_plants:
                if pt not in default_holder["q3_plant_types"]:
                    default_holder["q3_plant_types"].append(pt)
            for bt in top_breeds:
                if bt not in default_holder["q4_breed_types"]:
                    default_holder["q4_breed_types"].append(bt)
            if top_plants and top_breeds:
                default_holder["q2_farming_type"] = "BOTH"
            elif top_plants:
                default_holder["q2_farming_type"] = "BOTH" if default_holder.get("q2_farming_type") == "BREEDING" else "PLANTING"
            elif top_breeds:
                default_holder["q2_farming_type"] = "BOTH" if default_holder.get("q2_farming_type") == "PLANTING" else "BREEDING"
            if top_skills:
                default_holder["q7_skill_intent"] = True
                for sk in top_skills:
                    if sk not in default_holder["q7_skill_types"]:
                        default_holder["q7_skill_types"].append(sk)
            if top_public_job is True:
                default_holder["q8_public_job_intent"] = True
            if top_loan is True:
                default_holder["q5_loan_intent"] = "WILLING"
            if top_ent is True and not default_holder.get("q1_income_way"):
                default_holder["q1_income_way"] = "ENTREPRENEURSHIP"
            for wl in top_work_locs:
                nw = _norm_work_loc(wl)
                if nw and not default_holder.get("q6_work_location"):
                    default_holder["q6_work_location"] = nw
            for ot in top_others:
                if ot not in default_holder.setdefault("other_topics", []):
                    default_holder["other_topics"].append(ot)

        scored_members: list[dict[str, Any]] = []
        for idx, mem in enumerate(member_records, start=1):
            linked_ref, linked_role = cls._link_household_member(
                mem.get("member_name") or f"问卷成员{idx}",
                hh_members,
                idx,
            )
            mem["matched_member_ref_id"] = mem.get("matched_member_ref_id") or linked_ref
            mem["matched_role_name"] = mem.get("matched_role_name") or linked_role
            cls._score_member_survey(mem)
            # 自由问卷仅写明其他未来方向（如农机/林下经济/电商）时给予中等意愿基准分
            if mem.get("score", 0.0) == 0.0 and mem.get("other_topics"):
                mem["score"] = 6.0
                mem["level"] = _willingness_level(6.0)
            if cls._has_meaningful_answers(mem):
                scored_members.append(mem)

        if not scored_members:
            return base

        total_score = round(sum(m["score"] for m in scored_members) / len(scored_members), 2)
        household_level = _willingness_level(total_score)
        directives = cls._build_directives(scored_members)
        # 若模型明确判定仅务工/创业且无任何种植意向，遵循 suppress_planting
        if top_suppress is True and not directives["supplement_planting"]:
            directives["suppress_planting"] = True
        if top_loan is True:
            directives["prefer_micro_loan"] = True
        if top_ent is True:
            directives["prefer_entrepreneurship"] = True
        for wl in top_work_locs:
            nw = _norm_work_loc(wl)
            if nw and nw not in directives["work_location_hints"]:
                directives["work_location_hints"].append(nw)

        family_resources = dict(base.get("family_resources") or {})
        other_will = str(base.get("other_willingness") or "").strip()
        if not other_will and extra_future_hints:
            other_will = "；".join(str(x).strip() for x in extra_future_hints[:3] if str(x).strip())
        elif not other_will and directives["target_other_topics"]:
            other_will = "、".join(directives["target_other_topics"][:4])

        summary_label = cls._build_summary_label(
            scored_members, total_score, household_level, family_resources
        )
        retrieval_keywords = cls._build_retrieval_keywords(directives, other_will)
        return {
            "has_survey": True,
            "source": "LLM_ENHANCED" if base.get("has_survey") else "LLM_DYNAMIC",
            "family_resources": family_resources,
            "member_surveys": scored_members,
            "household_total_score": total_score,
            "household_willingness_level": household_level,
            "other_willingness": other_will,
            "summary_label": summary_label,
            "retrieval_keywords": retrieval_keywords,
            "directives": directives,
        }

