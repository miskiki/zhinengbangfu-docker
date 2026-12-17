"""Shared domain taxonomy for policy role, narrow audiences, education stages,
industry crops, benefit family deduplication, and mutual-exclusion resolution.

中文说明：政策匹配共用的领域分类词典，统一负责——
1. 政策可执行性角色判定（可办理 / 参考性 / 用人单位侧 / 非实质性行政动作）；
2. 窄受众特殊标签识别（新生儿、孕产妇、孤儿、残疾儿童等硬性守卫，防误报）；
3. 学段识别与家庭成员学段推断；
4. 种养品种识别；
5. 待遇族归并键（用于省市县同名政策折叠去重）；
6. 互斥档位识别；
7. 务农事实研判与意愿驱动类政策门槛识别。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 1. Policy actionability role classification
# ---------------------------------------------------------------------------
_REFERENCE_TITLE_RE = re.compile(
    r"母文件|程序性规则|管理办法|工作指南|实施意见|实施细则|操作细则|政策沿革|的通知|劳务报酬比例|政策明白纸|"
    r"(?:安排方案|工作方案|实施方案|行动方案|标准通知|申报通知|工作通知)(?:[（(][^）)]{1,30}[）)])?$"
)
_EMPLOYER_SIDE_RE = re.compile(
    r"吸纳就业|用人单位|企业招用|基地吸纳|帮扶车间.{0,6}(?:奖补|补助|补贴)|"
    r"园区企业.{0,8}岗位补贴|产业基地.{0,8}岗位补贴|"
    r"经营主体|合作社.{0,6}(?:奖补|补助|补贴)|电商企业|服务站点补助"
)
_NON_SUBSTANTIVE_ADMIN_RE = re.compile(
    r"劝返|控辍保学|摸排|排查|宣讲|宣传|家访|建立台账|信息共享|1131|就业之家一站式|农村公路健康发展|"
    r"供水工程.{0,8}(?:建设|维养|规范化)|工程规范化建设"
)


def classify_policy_role(
    title: str,
    target_groups: str = "",
    content_text: str = "",
) -> str:
    """Classify whether a policy row is directly actionable for a household.

    中文说明：按标题优先级判定政策角色，返回四种取值之一——
    REFERENCE_POLICY（母文件/管理办法等参考性文件）、EMPLOYER_SIDE（补用人单位而非农户）、
    NON_SUBSTANTIVE_ADMIN（摸排/宣传等非实质性动作）、ACTIONABLE_HOUSEHOLD（农户可直接办理）。
    标题命中不到时才回落到目标群体文本判断。
    """
    t = (title or "").strip()
    if _REFERENCE_TITLE_RE.search(t):
        return "REFERENCE_POLICY"
    if _EMPLOYER_SIDE_RE.search(f"{t} {target_groups or ''}") or (
        content_text and len(content_text.strip()) <= 60 and _EMPLOYER_SIDE_RE.search(content_text)
    ):
        return "EMPLOYER_SIDE"
    if _NON_SUBSTANTIVE_ADMIN_RE.search(t):
        return "NON_SUBSTANTIVE_ADMIN"
    return "ACTIONABLE_HOUSEHOLD"


# ---------------------------------------------------------------------------
# 2. Narrow special-audience tags (HARD guards to prevent false positives)
# ---------------------------------------------------------------------------
SPECIAL_TAG_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("新生儿", re.compile(r"新生儿|出生48小时|42天内|遗传四项筛查|听力筛查")),
    ("孕产妇/备孕", re.compile(r"孕产妇|孕妇|产妇|妊娠\d|产前筛查|产前诊断|地中海贫血|婚检|孕优检|生育报销|叶酸|出生缺陷防控")),
    ("孤儿/事实无人抚养", re.compile(r"孤儿|事实无人抚养|福彩圆梦")),
    ("艾滋病病毒感染儿童", re.compile(r"艾滋病")),
    ("水库移民", re.compile(r"水库移民|库区移民")),
    ("计生二女户/独女户", re.compile(r"二女户|独女户|一女户|两女户|已扎.{0,6}(?:二女|独女|女户)")),
    ("独生子女家庭", re.compile(r"独生子女(?:父母|家庭|一家|奖励|补助|加分)")),
    ("计生特殊家庭", re.compile(r"计划生育|计生特殊|独生子女伤残|独生子女死亡|失独|特殊家庭.{0,6}抚慰金")),
    ("退捕渔民", re.compile(r"退捕渔民|专业捕捞渔民|兼业捕捞渔民")),
    ("失能/半失能", re.compile(r"(?:中度以上|经济困难.{0,4}|农村)?(?:半|部分|完全|重度)?失能(?:老年|老人|特困|人员)|失智(?:老年|老人)|生活不能自理|长期卧床")),
    ("高校毕业生", re.compile(r"高校毕业生|毕业学年|应届毕业生|大中专毕业生")),
    ("残疾儿童", re.compile(r"残疾儿童")),
    ("重度残疾", re.compile(r"重度残疾")),
    ("残疾人机动轮椅车", re.compile(r"机动轮椅车|轮椅车燃油")),
    ("先天性/特定病种", re.compile(r"先心病|先天性心脏病|唇腭裂|白内障|严重精神障碍|耐多药结核")),
    ("退役军人/优抚", re.compile(r"退役军人|退役士兵|退伍军人|优抚对象|军烈属|烈士遗属|参战退役|伤残军人")),
    ("失业/就业困难", re.compile(r"失业人员|就业困难人员|灵活就业人员")),
]


_BROAD_AID_IDENTITY_RE = re.compile(r"低保|特困|脱贫|监测|防止返贫|返贫致贫")


def extract_policy_special_tags(
    title: str,
    target_groups: str = "",
    conditions: str = "",
    content_text: str = "",
) -> list[str]:
    """Extract narrow special-audience tags that MUST be satisfied by the household/member.

    中文说明：这些标签是“硬守卫”——政策若只面向某窄受众（如新生儿、孕产妇、水库移民），
    家庭不具备该标签时不得推送。识别顺序：标题 → 目标群体 → 条件文本，越靠前越可信。
    返回空列表表示该政策没有窄受众限制。
    """
    t = title or ""
    cnd = conditions or ""
    cnt = content_text or ""
    tags: list[str] = []

    # 1. 妇幼/新生儿/孕产妇守卫（含“民生实事”“出生缺陷防控服务”等泛称标题，只要条件/内容主语为新生儿或孕妇）
    for stage_tag in ("新生儿", "孕产妇/备孕"):
        pat = dict(SPECIAL_TAG_PATTERNS)[stage_tag]
        if stage_tag == "新生儿" and re.search(r"资助参保|医保补助", t):
            continue
        if pat.search(t) or pat.search(cnd) or (t == "民生实事" and pat.search(cnt)):
            tags.append(stage_tag)

    for tag, pat in SPECIAL_TAG_PATTERNS:
        if tag in ("新生儿", "孕产妇/备孕"):
            continue
        if tag == "失能/半失能" and "全自理" in f"{t} {target_groups or ''} {cnd}":
            continue
        if pat.search(t) and tag not in tags:
            tags.append(tag)
    if tags:
        return tags

    tgt = target_groups or ""
    if not _BROAD_AID_IDENTITY_RE.search(tgt):
        for tag, pat in SPECIAL_TAG_PATTERNS:
            if tag == "失能/半失能" and "全自理" in f"{t} {tgt} {cnd}":
                continue
            if pat.search(tgt) and tag not in tags:
                tags.append(tag)
    if not tags and cnd:
        if "感染艾滋病病毒" in cnd or "艾滋病" in cnd:
            tags.append("艾滋病病毒感染儿童")
        elif "儿童" in t and re.search(r"父母(?:双方|一方).{0,18}(?:死亡|失踪|重残|服刑|戒毒|撤销监护)", cnd):
            tags.append("孤儿/事实无人抚养")
    if not tags and (cnd or cnt) and not _BROAD_AID_IDENTITY_RE.search(f"{tgt} {cnd}"):
        scan_src = f"{cnd} {cnt}" if len(cnt) <= 120 else cnd
        for tag in ("水库移民", "计生二女户/独女户", "独生子女家庭", "计生特殊家庭", "退捕渔民", "退役军人/优抚", "失能/半失能", "先天性/特定病种", "失业/就业困难", "残疾人机动轮椅车"):
            if tag == "失能/半失能" and "全自理" in f"{t} {tgt} {cnd}":
                continue
            pat = dict(SPECIAL_TAG_PATTERNS)[tag]
            if pat.search(scan_src) and tag not in tags:
                tags.append(tag)
    return tags


def extract_member_special_tags(text: str, health_tags: Optional[list[str]] = None) -> list[str]:
    """Extract narrow special-audience tags present in household/member facts.

    中文说明：从家庭/成员描述中抽取其已具备的窄受众标签，用于与政策要求的标签做交集比对。
    带否定前缀（不是/并非/无/没有）的表述会被跳过，避免“非孕妇”被误判为孕产妇。
    """
    tags: list[str] = []
    src = text or ""
    h_str = " ".join(health_tags or [])
    for tag, pat in SPECIAL_TAG_PATTERNS:
        if re.search(rf"(?:不是|并非|非|无|没有).{{0,4}}(?:{pat.pattern})", src):
            continue
        if tag == "孕产妇/备孕":
            if re.search(r"孕妇|孕产妇|怀孕|妊娠|产妇|备孕|分娩|待产", src):
                tags.append(tag)
            continue
        if tag == "失能/半失能":
            if re.search(r"(?:半|部分|完全|重度)?失能|失智|生活不能自理|长期卧床|瘫痪|植物人", f"{src} {h_str}"):
                tags.append(tag)
            continue
        if pat.search(src) or pat.search(h_str):
            if tag not in tags:
                tags.append(tag)
    if "返乡农民工" in src and not re.search(r"(?:不是|非|并非)返乡农民工", src):
        tags.append("返乡农民工")
    # Map explicit severe disability level (一级/二级残疾) to 重度残疾
    if "重度残疾" not in tags and re.search(r"[一二12]级.{0,4}残疾|重度.{0,4}残疾", f"{src} {h_str}"):
        tags.append("重度残疾")
    return tags


# ---------------------------------------------------------------------------
# 3. Education stage taxonomy
# ---------------------------------------------------------------------------
EDU_STAGE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("学前", re.compile(r"学前|幼儿园|学龄前")),
    ("小学", re.compile(r"小学|(?<![高中职专技院学大硕博])[一二三四五六1-6]年级|义务教育")),
    ("初中", re.compile(r"初中|初[一二三]|[七八九7-9]年级|义务教育")),
    ("高中", re.compile(r"普通高中|高中阶段|高[一二三]|高中(?!职)")),
    ("中职", re.compile(r"中职|中等职业|中专|(?<!高)职高|技工学校|技工院校|技校|技师学院|雨露计划")),
    ("高职", re.compile(r"高职|高等职业|高职高专|高专|雨露计划")),
    ("本专科", re.compile(r"本专科|本科|专科|大专|高职高专|普通高校|高校学生|大学生|高考入学|生源地信用助学贷款|国家助学贷款|高等教育(?!—研究生)")),
    ("研究生", re.compile(r"研究生|硕士|博士")),
]


def _strip_edu_exclusion_clauses(text: str) -> str:
    """剔除学段描述中的排除性括号/分句（如“不包括已享受中职国家助学金的学生”），防止排除对象被误抽成适用学段。"""
    cleaned = re.sub(r"[（(]\s*(?:不包括|不含|不包含|除外)[^）)]*[）)]", " ", text or "")
    cleaned = re.sub(r"(?:不包括|不含|不包含)[^。；;\n]+", " ", cleaned)
    return cleaned


_NON_COMPULSORY_EDU_RE = re.compile(
    r"幼儿园|学前|学龄前|普通高中|高中|高[一二三]|中职|中专|(?<!高)职高|技校|技工学校|技工院校|技师学院|中等职业|高职|高职高专|大专|高专|高等职业|大学|本科|专科|高校|本专科|研究生|硕士|博士"
)


def _match_edu_stages_in_text(text: str) -> list[str]:
    """在清洗后的文本中抽取学段，出现非义务教育学段词时不再把“一、二、三年级”误判为小学。"""
    cleaned = _strip_edu_exclusion_clauses(text)
    if not cleaned.strip():
        return []
    has_non_compulsory = bool(_NON_COMPULSORY_EDU_RE.search(cleaned))
    stages: list[str] = []
    for stage, pat in EDU_STAGE_PATTERNS:
        if stage == "小学" and has_non_compulsory:
            if re.search(r"小学|义务教育", cleaned) and stage not in stages:
                stages.append(stage)
            continue
        if pat.search(cleaned) and stage not in stages:
            stages.append(stage)
    return stages


def extract_policy_education_stages(
    title: str,
    target_groups: str = "",
    conditions: str = "",
    category_1: str = "",
    content_text: str = "",
) -> list[str]:
    """Extract applicable education stages for an education policy.

    中文说明：对教育类及中高考/升学节点类政策生效；识别顺序为升学考试节点 → 标题 → 目标群体+条件 → 正文。
    抽取前先剔除“不包括/不含”排除分句，并在非义务教育语境下避免把“一、二、三年级”误判为小学。
    义务教育保障类政策若未写明学段，默认限定为小学/初中。
    """
    t = title or ""
    cnd = conditions or ""
    # 中考/高考/考取大学等明确升学节点政策必须绑定对应学段，严禁推给无对应学段学生的家庭
    if "中考" in t:
        return ["初中"]
    if "高考加分" in t:
        return ["高中"]
    if re.search(r"高考入学|考取大学|大学新生|滋蕙计划|入学政府资助|高等教育新生", f"{t} {cnd}"):
        return ["本专科", "高职"]
    if "教育" not in (category_1 or "") and not re.search(
        r"学前|幼儿园|义务教育|寄宿生|非寄宿生|寄宿制|高中|中职|高职|雨露计划|助学金|助学贷款|免学费|免学杂费|课后服务|高考入学|研究生|本专科|中考|高考|考取大学|滋蕙计划",
        f"{t} {cnd}",
    ):
        return []
    # Prefer title first (most accurate); fall back to target + conditions, then content_text
    stages = _match_edu_stages_in_text(t)
    if not stages:
        stages = _match_edu_stages_in_text(f"{target_groups or ''} {cnd}")
    if not stages and content_text:
        stages = _match_edu_stages_in_text(content_text)
    # 义务教育保障类（含寄宿生/非寄宿生补助、营养改善等）若未显式写明学段，默认限定小学/初中
    if not stages and (
        category_1 == "义务教育保障"
        or any(w in t for w in ("寄宿生", "非寄宿生", "营养改善"))
    ):
        stages = ["小学", "初中"]
    return stages


def infer_member_education_stages(
    text: str = "",
    age: Optional[int] = None,
    is_student: Optional[bool] = None,
) -> list[str]:
    """Infer education stage(s) of a student member from text and/or age.

    中文说明：先按文本关键词识别（出现非义务教育关键词时，不再把“一二三年级”当作小学，
    避免“高一”被误判为小学一年级）；文本无线索时再按年龄区间兜底推断。
    """
    stages: list[str] = []
    src = text or ""
    has_non_compulsory = bool(
        re.search(r"幼儿园|学前|学龄前|普通高中|高中|高[一二三]|中职|中专|(?<!高)职高|技校|技工学校|技工院校|技师学院|中等职业|高职|高职高专|大专|高专|高等职业|大学|本科|专科|高校|本专科|研究生|硕士|博士", src)
    )
    for stage, pat in [
        ("学前", re.compile(r"幼儿园|学前|学龄前")),
        ("小学", re.compile(r"小学" if has_non_compulsory else r"小学|(?<![高中职专技院学大硕博])[一二三四五六1-6]年级")),
        ("初中", re.compile(r"初中|初[一二三]|[七八九7-9]年级")),
        ("高中", re.compile(r"普通高中|高中(?!职)|高[一二三]")),
        ("中职", re.compile(r"中职|中专|(?<!高)职高|技校|技工学校|技工院校|技师学院|中等职业")),
        ("高职", re.compile(r"高职|高职高专|大专|高专|高等职业")),
        ("本专科", re.compile(r"大学|本科|专科|大专|高职高专|高校|本专科")),
        ("研究生", re.compile(r"研究生|硕士|博士")),
    ]:
        if pat.search(src) and stage not in stages:
            stages.append(stage)
    if stages:
        return stages
    if is_student is True and age is not None:
        if 3 <= age <= 5:
            return ["学前"]
        if 6 <= age <= 12:
            return ["小学"]
        if 13 <= age <= 15:
            return ["初中"]
        if 16 <= age <= 18:
            return ["高中", "中职"]
        if 19 <= age <= 23:
            return ["高职", "本专科"]
        if 24 <= age <= 28:
            return ["研究生"]
    return stages


# ---------------------------------------------------------------------------
# 4. Industry crop/livestock taxonomy
# ---------------------------------------------------------------------------
INDUSTRY_CROP_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("水稻", re.compile(r"水稻|稻谷|早稻|晚稻|双季稻|再生稻")),
    ("油茶", re.compile(r"油茶")),
    ("蜜柚", re.compile(r"蜜柚|柚子")),
    ("脐橙", re.compile(r"脐橙|柑橘|橘柚")),
    ("茶叶", re.compile(r"茶叶|茶园|白茶|绿茶")),
    ("蔬菜", re.compile(r"蔬菜|大棚蔬菜|高山蔬菜|设施蔬菜")),
    ("中药材", re.compile(r"中药材|药材")),
    ("烟叶", re.compile(r"烟叶|烤烟")),
    ("牛", re.compile(r"肉牛|奶牛|黄牛|养牛|牛舍")),
    ("猪", re.compile(r"生猪|能繁母猪|养猪")),
    ("羊", re.compile(r"肉羊|山羊|黑山羊|养羊")),
    ("家禽", re.compile(r"家禽|肉禽|蛋禽|水禽|禽类|蛋鸡|肉鸡|土鸡|乌鸡|三黄鸡|麻鸭|番鸭|蛋鸭|肉鸭|养鸡|养鸭|养鹅|肉鸽|鸡鸭鹅|(?:养殖|散养|饲养|养)[^，。；\n]{0,8}(?:鸡|鸭|鹅)|(?:鸡|鸭|鹅)(?:、|/|和|及)(?:鸡|鸭|鹅)")),
    ("水产", re.compile(r"水产|养鱼|小龙虾|稻渔|稻虾|特种水产")),
    ("食用菌", re.compile(r"食用菌|香菇|木耳|竹荪")),
    ("蜜蜂", re.compile(r"蜜蜂|养蜂|中蜂")),
    ("红薯", re.compile(r"红薯|番薯|甘薯")),
    ("牧草", re.compile(r"牧草")),
    ("花生", re.compile(r"花生")),
    ("大豆", re.compile(r"大豆")),
    ("玉米", re.compile(r"玉米")),
    ("竹", re.compile(r"毛竹|竹林|雷竹")),
    ("蚕桑", re.compile(r"蚕桑|桑蚕")),
    ("林果", re.compile(r"林果|果树|猕猴桃|杨梅|蓝莓|桃树|水蜜桃|黄桃|蜜桃|李子|奈李|梨树|雪梨|翠冠梨|葡萄|火龙果")),
]

# 非具体种养品种的泛化/设施/农机/耕地类标签，不应作为具体农作物品种强匹配
NON_CROP_INDUSTRY_PLACEHOLDER_RE = re.compile(
    r"农机购置|农业机械|农机具|农机补贴|农业机械化|承包耕地|耕地地力|耕地保护|^耕地$|"
    r"农业设施|设施设备|产业奖补|到户产业奖补|经营主体奖补|联农带农|产业帮扶|"
    r"一般农户|其他种植|其他养殖|其他产业|^其他$|^综合$|^通用$|^一般$"
)

PLANTING_CROP_CANONICALS: frozenset[str] = frozenset({
    "水稻", "油茶", "蜜柚", "脐橙", "茶叶", "蔬菜", "中药材", "烟叶",
    "食用菌", "红薯", "牧草", "花生", "大豆", "玉米", "竹", "蚕桑", "林果",
})
BREEDING_CROP_CANONICALS: frozenset[str] = frozenset({
    "牛", "猪", "羊", "家禽", "水产", "蜜蜂",
})

# 种养品种双向同义词与上下位词簇（用于规则引擎与意向匹配协同）
# 注意：窄品种（鸡/鸭/鹅、猪/牛/羊）不得共享泛词“畜禽”，避免家禽与牛羊互相误命中；
# 仅“家畜”覆盖猪牛羊兔、“家禽”覆盖鸡鸭鹅鸽、“畜禽”覆盖家禽+家畜。
_CROP_SYNONYM_CLUSTERS: dict[str, set[str]] = {
    "家禽": {
        "家禽", "肉禽", "蛋禽", "蛋禽（种禽）", "水禽", "禽类", "其他家禽",
        "鸡", "鸭", "鹅", "土鸡", "肉鸡", "蛋鸡", "乌鸡", "三黄鸡", "泰和乌鸡",
        "麻鸭", "番鸭", "蛋鸭", "肉鸭", "灰鹅", "狮头鹅", "朗德鹅", "鸡鸭鹅", "鸡鸭鹅养殖",
        "鸽", "肉鸽", "鹌鹑",
    },
    "鸡": {
        "鸡", "土鸡", "肉鸡", "蛋鸡", "乌鸡", "三黄鸡", "泰和乌鸡", "鸡鸭鹅", "鸡鸭鹅养殖",
        "家禽", "肉禽", "蛋禽", "蛋禽（种禽）", "其他家禽", "禽类",
    },
    "鸭": {
        "鸭", "麻鸭", "番鸭", "蛋鸭", "肉鸭", "水禽", "鸡鸭鹅", "鸡鸭鹅养殖",
        "家禽", "肉禽", "蛋禽", "蛋禽（种禽）", "其他家禽", "禽类",
    },
    "鹅": {
        "鹅", "灰鹅", "狮头鹅", "朗德鹅", "水禽", "鸡鸭鹅", "鸡鸭鹅养殖",
        "家禽", "肉禽", "其他家禽", "禽类",
    },
    "家畜": {
        "家畜", "牲畜", "其他牲畜", "猪", "生猪", "能繁母猪", "肥猪", "肥猪养殖",
        "牛", "肉牛", "肉牛养殖", "黄牛", "奶牛", "羊", "肉羊", "山羊", "黑山羊", "兔", "肉兔", "驴",
    },
    "畜禽": {
        "畜禽", "家禽", "家畜", "牲畜", "其他家禽", "其他牲畜", "肉禽", "蛋禽", "蛋禽（种禽）",
        "水禽", "禽类", "鸡", "鸭", "鹅", "鸡鸭鹅", "鸡鸭鹅养殖", "猪", "生猪", "肥猪",
        "牛", "肉牛", "羊", "肉羊", "山羊", "兔", "鸽", "肉鸽",
    },
    "猪": {"猪", "生猪", "能繁母猪", "肥猪", "肥猪养殖"},
    "牛": {"牛", "肉牛", "肉牛养殖", "黄牛", "奶牛"},
    "羊": {"羊", "肉羊", "山羊", "黑山羊"},
    "水产": {"水产", "水产养殖", "畜禽水产业", "鱼", "养鱼", "淡水鱼", "小龙虾", "虾", "蟹", "甲鱼", "蛙", "稻渔", "稻虾", "泥鳅", "黄鳝"},
    "蜜蜂": {"蜜蜂", "中蜂", "养蜂", "蜜蜂养殖"},
    "水稻": {"水稻", "稻谷", "早稻", "晚稻", "双季稻", "再生稻", "粮食作物", "粮油"},
    "稻谷": {"水稻", "稻谷", "早稻", "晚稻", "双季稻", "再生稻", "粮食作物", "粮油"},
    "蔬菜": {"蔬菜", "大棚蔬菜", "高山蔬菜", "设施蔬菜", "辣椒", "莲藕", "白莲"},
    "林果": {"林果", "果业", "果树", "果木", "水果", "水果种植", "脐橙", "柑橘", "柑桔", "蜜柚", "柚子", "猕猴桃", "杨梅", "蓝莓", "桃", "桃树", "黄桃", "李子", "奈李", "梨", "雪梨", "葡萄", "火龙果"},
    "水果": {"林果", "果业", "果树", "果木", "水果", "水果种植", "脐橙", "柑橘", "柑桔", "蜜柚", "柚子", "猕猴桃", "杨梅", "蓝莓", "桃", "桃树", "黄桃", "李子", "奈李", "梨", "雪梨", "葡萄", "火龙果"},
    "中药材": {"中药材", "药材", "黄精", "吴茱萸", "栀子", "白芷", "枳壳", "艾草", "金银花"},
    "油茶": {"油茶", "茶油"},
    "茶叶": {"茶叶", "茶园", "白茶", "绿茶", "红茶"},
}


def is_non_crop_industry_placeholder(label: str) -> bool:
    """判断三级分类或品种字段是否属于农机/耕地/泛化类非具体品种占位标签。"""
    s = (label or "").strip()
    if not s:
        return True
    return bool(NON_CROP_INDUSTRY_PLACEHOLDER_RE.search(s))


def _expand_crop_tokens(term: str) -> set[str]:
    """把单个种养品种词扩展为自身 + 规范品种 + 所属同义上下位词集合。"""
    t = (term or "").strip()
    if not t:
        return set()
    out: set[str] = {t}
    # 剥除常见括号说明与“养殖/种植”后缀便于对齐
    bare = re.sub(r"[（(][^）)]*[）)]", "", t).strip()
    if bare:
        out.add(bare)
    stripped = re.sub(r"(?:养殖|种植|栽培|补助|补贴|奖补)$", "", bare or t).strip()
    if stripped and len(stripped) >= 1:
        out.add(stripped)
    for canonical in extract_industry_crops(title=t):
        out.add(canonical)
    # 若本身命中小词簇，加入该簇所有同义词
    seeds = list(out)
    for seed in seeds:
        if seed in _CROP_SYNONYM_CLUSTERS:
            out.update(_CROP_SYNONYM_CLUSTERS[seed])
    return out


def crops_semantically_match(fam_crops: list[str], allowed_crops: list[str]) -> list[str]:
    """判断家庭种养品种与政策要求品种是否语义匹配，返回命中的家庭品种列表。"""
    if not fam_crops or not allowed_crops:
        return []
    allowed_clean = [str(a).strip() for a in allowed_crops if str(a).strip()]
    if not allowed_clean:
        return []
    allowed_expanded: set[str] = set()
    for a in allowed_clean:
        allowed_expanded.update(_expand_crop_tokens(a))
    hits: list[str] = []
    for fc in fam_crops:
        fc_str = str(fc).strip()
        if not fc_str:
            continue
        fc_tokens = _expand_crop_tokens(fc_str)
        matched = bool(fc_tokens & allowed_expanded)
        if not matched:
            for a in allowed_clean:
                a_bare = re.sub(r"[（(][^）)]*[）)]", "", a).strip()
                if (len(fc_str) >= 2 and fc_str in a_bare) or (len(a_bare) >= 2 and a_bare in fc_str):
                    matched = True
                    break
        if matched and fc_str not in hits:
            hits.append(fc_str)
    return hits


def extract_industry_crops(
    title: str = "",
    category_3: str = "",
    conditions: str = "",
) -> list[str]:
    """Extract specific crop/livestock tags from a policy or household text.

    中文说明：优先在“标题+三级分类”中匹配（噪音少、精度高），只有匹配不到时才回落到条件文本，
    避免通用模板句里的“产业”字样把无关品种带进来。
    """
    # Check title + category_3 first to avoid noisy boilerplate matches
    primary = f"{title or ''} {category_3 or ''}"
    crops: list[str] = []
    for crop, pat in INDUSTRY_CROP_PATTERNS:
        if pat.search(primary) and crop not in crops:
            crops.append(crop)
    if not crops and conditions:
        for crop, pat in INDUSTRY_CROP_PATTERNS:
            if pat.search(conditions) and crop not in crops:
                crops.append(crop)
    return crops


# ---------------------------------------------------------------------------
# 5. Semantic Benefit Family Key (for Province/City/County folding & dedup)
# ---------------------------------------------------------------------------
_BENEFIT_FAMILY_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("低保标准", re.compile(r"(?:最低生活保障|城乡低保|农村低保|城市低保).{0,8}(?:标准|省定标准|保障|$)")),
    ("特困供养标准", re.compile(r"特困人员.{0,8}(?:基本生活|供养|救助供养)")),
    ("特困照料护理", re.compile(r"特困人员.{0,6}照料护理")),
    ("医疗救助", re.compile(r"医疗救助(?!.*母文件)")),
    ("大病保险", re.compile(r"大病保险")),
    ("资助参保", re.compile(r"资助参保|医保补助|定额医保补助|参保资助")),
    ("先诊疗后付费", re.compile(r"先诊疗后付费")),
    ("一站式结算", re.compile(r"一站式结算")),
    ("专项救治", re.compile(r"专项救治")),
    ("雨露计划", re.compile(r"雨露计划")),
    ("义务教育生活补助", re.compile(r"义务教育.{0,12}(?:生活补助|寄宿生补助|非寄宿生补助)")),
    ("义务教育免学杂费", re.compile(r"义务教育.{0,8}免学杂费")),
    ("普通高中国家助学金", re.compile(r"普通高中.{0,6}国家助学金")),
    ("普通高中免学费", re.compile(r"普通高中.{0,6}免学(?:杂)?费")),
    ("中职国家助学金", re.compile(r"(?:中等职业|中职).{0,6}国家助学金")),
    ("中职免学费", re.compile(r"(?:中等职业|中职).{0,6}免学费")),
    ("学前教育资助", re.compile(r"学前教育.{0,6}(?:资助|补助)")),
    ("本专科国家助学金", re.compile(r"(?:本专科|普通高校).{0,6}国家助学金")),
    ("研究生国家助学金", re.compile(r"研究生.{0,6}国家助学金")),
    ("国家助学贷款", re.compile(r"(?:国家|生源地信用)助学贷款")),
    ("高考入学资助", re.compile(r"高考入学.{0,6}资助")),
    ("帮扶小额信贷", re.compile(r"小额信贷")),
    ("防贫保险", re.compile(r"防贫保(?:险)?")),
    ("公益性岗位", re.compile(r"(?:公益性岗位|乡村公益岗位|保洁员等从事公益性)")),
    ("省外务工交通补贴", re.compile(r"(?:省外|跨省|外出)务工.{0,8}交通(?:补贴|补助)")),
    ("就业技能培训补贴", re.compile(r"(?:免费)?(?:就业|职业)技能培训")),
    ("职业培训生活费补贴", re.compile(r"(?:职业|技能)培训生活费补贴")),
    ("养老保险代缴", re.compile(r"养老保险.{0,8}代缴|代缴.{0,6}养老保险|贫困人员基本养老保险应保尽保")),
    ("危房改造", re.compile(r"危房改造")),
    ("困难残疾人生活补贴", re.compile(r"困难残疾人生活补贴")),
    ("重度残疾人护理补贴", re.compile(r"重度残疾人护理补贴")),
    ("残疾人轮椅车燃油补贴", re.compile(r"机动轮椅车燃油补贴")),
    ("高龄补贴", re.compile(r"高龄(?:老人)?补贴|80周岁以上老年人")),
    ("到户产业奖补", re.compile(r"到户产业奖补")),
]

_REGION_PREFIX_RE = re.compile(
    r"^(?:江西省|[\u4e00-\u9fa5]{2,4}(?:市|县|区|管理局|新区管委会|经开区))+"
)
_YEAR_PREFIX_RE = re.compile(r"^20\d{2}年?")
_PARENS_SUFFIX_RE = re.compile(r"[（(][^（）()]{0,24}(?:口径|文号|省定|省级|赣[农金财民人教医卫住水林乡].*?)[）)]")
_GENERIC_SUFFIX_RE = re.compile(r"(?:政策标准|补贴标准|补助标准|保障标准|标准|政策)$")


def normalize_policy_title(title: str) -> str:
    """Normalize a policy title by stripping region prefixes, years, doc codes, and generic suffixes.

    中文说明：依次剥离年份、省市县区前缀、括号内口径/文号、通用后缀（“标准/政策”等），
    使“江西省农村低保标准”与“农村低保”归并为同一键；全部剥空时回退到原文，防止生成空键。
    """
    t = unicodedata.normalize("NFKC", title or "").strip()
    t = re.sub(r"\s+", "", t)
    t = _YEAR_PREFIX_RE.sub("", t)
    t = _REGION_PREFIX_RE.sub("", t)
    t = _PARENS_SUFFIX_RE.sub("", t)
    t = _GENERIC_SUFFIX_RE.sub("", t)
    return t or re.sub(r"\s+", "", unicodedata.normalize("NFKC", title or ""))


def compute_benefit_family_key(
    category_1: str,
    category_2: Optional[str],
    category_3: Optional[str],
    title: str,
    *,
    category_path: Optional[list[str]] = None,
) -> tuple[str, str]:
    """Return a semantic (group_type, canonical_family_key) for folding provincial/county & duplicate rows.

    中文说明：支持逐级多级分类（一级 → 二级 → 三级 → 未来四级/五级…）的待遇族归并键：
    - 产业帮扶含明确三级及以上细分品类（如油茶、早稻、肉牛、四级低产林改造等）时，按完整子路径独立成键，避免不同品种被误折叠；
    - 其他类别命中固定待遇族（低保/医疗救助/雨露计划等）时归入对应 BENEFIT_FAMILY（若存在四级及以上细分则保留最细层级避免跨细项覆盖）；
    - 其余情况按规范化分类路径 + 规范化标题成键。
    """
    t = unicodedata.normalize("NFKC", title or "").strip()
    norm_t = normalize_policy_title(t)
    clean_cat3 = (category_3 or "").strip()
    deep_levels = [
        str(x).strip()
        for x in (category_path[2:] if category_path and len(category_path) > 2 else ([clean_cat3] if clean_cat3 else []))
        if str(x or "").strip() and str(x).strip() not in ("其他", "无", "通用", "种植业", "养殖业")
    ]
    if category_1 == "产业帮扶" and deep_levels:
        return ("INDUSTRY_CROP", f"{norm_t}:{'/'.join(deep_levels)}")

    for fam_name, pat in _BENEFIT_FAMILY_RULES:
        if pat.search(t):
            # 若未来政策在既有待遇族下进一步细分至四级/五级，按最细层级保留独立键
            if category_path and len(category_path) >= 4:
                return ("BENEFIT_FAMILY", f"{fam_name}:{'/'.join(category_path[3:])}")
            return ("BENEFIT_FAMILY", fam_name)

    if category_1 == "产业帮扶" and clean_cat3:
        return ("INDUSTRY_CROP", f"{norm_t}:{clean_cat3}")

    if category_path and len(category_path) >= 4:
        return ("NORMALIZED_TITLE", f"{'/'.join(category_path)}:{norm_t}")

    return ("NORMALIZED_TITLE", f"{category_1 or ''}:{norm_t}")


# ---------------------------------------------------------------------------
# 6. Mutual-exclusion tier detection
# ---------------------------------------------------------------------------
def detect_mutex_group(title: str) -> Optional[tuple[str, str]]:
    """Detect mutually exclusive tier group and sub-tier for a measure.

    中文说明：同一待遇族内存在区域档/自理失能档/寄宿档等互斥档位时，
    返回 (档位组, 具体档位)，上层据此只保留匹配到的那一档，避免同族多档重复推荐。
    无互斥关系时返回 None。
    """
    t = title or ""
    if "特困人员照料护理补贴" in t:
        for tier in ("一类区域", "二类区域", "三类区域"):
            if tier in t:
                return ("特困照料护理区域档", tier)
    if "特困" in t and ("失能" in t or "全自理" in t):
        if "全自理" in t:
            return ("特困自理失能档", "全自理")
        if "失能" in t:
            return ("特困自理失能档", "失能/半失能")
    if "义务教育" in t and ("寄宿生" in t or "非寄宿生" in t):
        if "非寄宿" in t:
            return ("义务教育寄宿档", "非寄宿")
        return ("义务教育寄宿档", "寄宿")
    return None


# ---------------------------------------------------------------------------
# 7. Farming-fact assessment & willingness-driven policy gate
# ---------------------------------------------------------------------------
_FARMING_FACT_RE = re.compile(
    r"务农|耕地\s*[1-9]|耕地面积.{0,6}[1-9]|承包(?:耕地|地|田)|农田|水田|旱地|林地|果园|"
    r"(?:种植|养殖).{0,12}(?:\d+|水稻|稻谷|油茶|蔬菜|果|牛|羊|猪|鸡|鸭|鹅|家禽|家畜|鱼|蜜蜂|茶叶|脐橙|蜜柚)|"
    r"农林产品|农业生产|生产经营性收入.{0,12}(?:总收入\s*[1-9]|[1-9]\d*)"
)
_NO_FARMING_RE = re.compile(r"无耕地|没有耕地|不务农|未务农|无农田|无人务农")


def assess_household_farming_facts(
    facts: dict[str, Any],
    raw_text: str = "",
    survey_profile: Optional[dict[str, Any]] = None,
) -> bool:
    """Return True if the household has actual farming/farmland/agri-forestry facts or farming willingness.

    中文说明：产业类政策只在家庭确有务农事实或调研表达出种植/养殖意愿时才推送；
    文本命中“无耕地/不务农”等否定表述时不算务农，避免给纯务工家庭误推农业补贴。
    """
    if facts.get("has_industry_need") or (facts.get("industry_crops") or []) or facts.get("has_farmland"):
        return True
    try:
        if float(facts.get("business_income") or 0) > 0:
            return True
    except (TypeError, ValueError):
        pass
    for res_src in (facts.get("family_resources"), (survey_profile or {}).get("family_resources") if isinstance(survey_profile, dict) else None):
        if isinstance(res_src, dict):
            for rk, rv in res_src.items():
                if any(k in str(rk) for k in ("耕地", "林地", "林果", "牧草", "水面", "水田", "旱地")):
                    try:
                        if float(rv) > 0:
                            return True
                    except (TypeError, ValueError):
                        pass
    if isinstance(survey_profile, dict) and survey_profile.get("has_survey"):
        directives = survey_profile.get("directives") or {}
        if directives.get("supplement_planting") or directives.get("supplement_breeding"):
            return True
    txt = raw_text or ""
    if txt and _FARMING_FACT_RE.search(txt) and not _NO_FARMING_RE.search(txt):
        return True
    return False


def classify_policy_intent_gate(
    title: str,
    category_1: str = "",
    conditions: str = "",
) -> Optional[str]:
    """Identify policies that require specific household activity or subjective willingness
    (rather than being unconditional safety-net entitlements).

    中文说明：返回意愿/行为门槛类型（如 FINANCE_LOAN、SKILL_TRAINING、MIGRANT_TRANSPORT），
    上层据此要求家庭具备相应事实或意愿才推送；无门槛（普惠兜底类）返回 None。
    """
    t = (title or "").strip()
    c1 = (category_1 or "").strip()

    # 1. 农机购置/农林生产设施类（生产生活条件改善）
    if any(w in t for w in ("农机购置", "农机补贴", "农机报废", "农业机械", "耕地地力保护")):
        return "AGRI_EQUIPMENT"

    # 2. 金融信贷/贴息类（小额信贷、创业担保贷款等）
    if c1 == "金融帮扶" and any(w in t for w in ("小额信贷", "信贷通", "贷款", "贴息")):
        return "FINANCE_LOAN"

    # 3. 创业补贴/创业培训类（强意愿驱动）
    if any(w in t for w in ("创业补贴", "创业培训", "低成本创业", "创业担保贷款", "就业创业贷款")):
        return "ENTREPRENEURSHIP"

    # 已完成鉴定的补贴由证书和鉴定事实判断。
    if "技能鉴定补贴" in t:
        return None
    if any(w in t for w in ("技能培训", "职业培训", "乡村工匠")):
        return "SKILL_TRAINING"

    # 5. 公益性岗位类（意愿驱动）
    if c1 == "公益岗位帮扶" or any(w in t for w in ("公益性岗位", "乡村公益岗位")):
        return "PUBLIC_JOB"

    # 6. 外出/省外务工交通补贴（需明确外出/省外务工事实）
    if any(w in t for w in ("务工交通补贴", "一次性交通补贴", "交通补贴")):
        return "MIGRANT_TRANSPORT"

    # 7. 求职补贴（需应届高校毕业生/明确求职身份）
    if "求职补贴" in t or "求职创业补贴" in t:
        return "JOB_SEEKING"

    # 8. 免费疾病筛查/体检/义诊（如结直肠癌筛查、两癌筛查、健康体检：无患病/非因病家庭不建议推送）
    if any(w in t for w in ("结直肠癌筛查", "两癌筛查", "宫颈癌筛查", "乳腺癌筛查", "肺癌筛查", "胃癌筛查", "免费体检", "健康体检", "义诊")):
        return "HEALTH_SCREENING"

    # 9. 倾斜救助/低保边缘/刚性支出互斥或高收入门槛控制
    if "倾斜救助" in t:
        return "TILTED_MEDICAL_AID"

    return None

