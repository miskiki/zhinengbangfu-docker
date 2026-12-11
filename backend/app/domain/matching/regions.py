"""Administrative scope matching for the Jiangxi policy catalog.

中文说明：江西省政策目录的行政区划范围匹配工具，负责识别与归一化省、市、区县、乡镇/街道层级。
"""

import re


CITY_DISTRICTS = {
    "南昌市": "东湖区 西湖区 青云谱区 青山湖区 新建区 红谷滩区 南昌县 安义县 进贤县 南昌经济技术开发区 湾里管理局 赣江新区",
    "景德镇市": "珠山区 昌江区 浮梁县 乐平市",
    "萍乡市": "安源区 湘东区 莲花县 上栗县 芦溪县 萍乡经济技术开发区 武功山风景名胜区",
    "九江市": "濂溪区 浔阳区 柴桑区 武宁县 修水县 永修县 德安县 都昌县 湖口县 彭泽县 瑞昌市 共青城市 庐山市 八里湖新区 九江经济技术开发区",
    "新余市": "渝水区 分宜县 仙女湖区",
    "鹰潭市": "月湖区 余江区 贵溪市 信江新区 鹰潭高新技术产业开发区 龙虎山管委会",
    "赣州市": "章贡区 南康区 赣县区 信丰县 大余县 上犹县 崇义县 安远县 龙南市 定南县 全南县 宁都县 于都县 兴国县 会昌县 寻乌县 石城县 瑞金市 赣州经济技术开发区 蓉江新区",
    "吉安市": "吉州区 青原区 吉安县 吉水县 峡江县 新干县 永丰县 泰和县 遂川县 万安县 安福县 永新县 井冈山市 井冈山经济技术开发区",
    "宜春市": "袁州区 奉新县 万载县 上高县 宜丰县 靖安县 铜鼓县 丰城市 樟树市 高安市 宜春经济技术开发区",
    "抚州市": "临川区 东乡区 南城县 黎川县 南丰县 崇仁县 乐安县 宜黄县 金溪县 资溪县 广昌县 抚州高新区 东临新区",
    "上饶市": "信州区 广丰区 广信区 玉山县 铅山县 横峰县 弋阳县 余干县 鄱阳县 万年县 婺源县 德兴市 三清山 上饶经济技术开发区",
}
DISTRICT_CITY = {district: city for city, districts in CITY_DISTRICTS.items() for district in districts.split()}
PROVINCE_SCOPES = {"江西省", "江西省全省", "全省"}
ALIASES = {"三清山管委会": "三清山", "信江新区管委会": "信江新区"}
SCOPE_SEPARATOR = re.compile(r"[,，、;；\s]+")

_TOWN_SUFFIX_RE = re.compile(
    r"(?:街道办事处|办事处|民族乡|畲族乡|林场总场|良种场|营林场|园艺场|垦殖场|乡|镇|街道|林场|社区)$"
)
_TOWN_EXTRACT_AFTER_AREA_RE = re.compile(
    r"([\u4e00-\u9fa5]{1,8}?(?:街道办事处|办事处|民族乡|畲族乡|林场总场|良种场|营林场|园艺场|垦殖场|乡|镇|街道|林场))"
)
_TOWN_STOPWORDS = {
    "乡镇", "本乡镇", "村镇", "某乡", "某些乡", "街道办", "全乡", "全镇", "各乡", "各镇", "各乡镇",
    "省内", "外省", "省外", "县区", "设区市", "本县", "全县",
    "城乡", "参加城乡", "全家参加城乡", "居民医保",
}


def is_town_scope(scope: str) -> bool:
    """判断范围字符串是否为乡镇/街道级（含林场、社区等基层单位）。

    省级、市级、区县级名称统一返回 False；空值也返回 False。
    """
    s = (scope or "").strip()
    if not s or s in PROVINCE_SCOPES or s in DISTRICT_CITY or s in CITY_DISTRICTS:
        return False
    return bool(_TOWN_SUFFIX_RE.search(s))


def normalize_town(town: str) -> str:
    """归一化乡镇/街道名称：去掉省、市、区县前缀，并统一“街道办事处”写法。

    输入为空时返回空字符串；只做名称清洗，不校验该乡镇是否真实存在。
    """
    s = (town or "").strip()
    if not s:
        return ""
    # 剥离可能附带的省/市/县前缀，如 "贵溪市耳口乡" -> "耳口乡"
    s = s.removeprefix("江西省")
    for city in CITY_DISTRICTS:
        if s.startswith(city) and len(s) > len(city):
            s = s[len(city):]
            break
    for dist in DISTRICT_CITY:
        if s.startswith(dist) and len(s) > len(dist):
            s = s[len(dist):]
            break
    # 统一 "象湖街道办事处" 与 "象湖街道"
    if s.endswith("街道办事处"):
        s = s[:-3]
    return s.strip()


def extract_town(text: str) -> str | None:
    """从文本中抽取乡镇/街道名称。

    优先识别紧跟在区县名后的乡镇，再用带行政边界词的规则兜底；无法识别返回 None。
    """
    if not text:
        return None
    # 1. 优先匹配紧跟在区县名后的乡镇/街道名称（支持 "进贤县-梅庄镇" 或 "莲花县荷塘乡"）
    for dist in sorted(DISTRICT_CITY.keys(), key=len, reverse=True):
        idx = text.find(dist)
        if idx != -1:
            tail = text[idx + len(dist): idx + len(dist) + 16].lstrip("-—·:： ")
            m = _TOWN_EXTRACT_AFTER_AREA_RE.match(tail)
            if m:
                cand = m.group(1).strip()
                if (
                    cand not in _TOWN_STOPWORDS
                    and len(cand) >= 2
                    and not any(w in cand for w in ("参加", "城乡", "医保", "居民", "村镇", "政策", "补助"))
                ):
                    return cand
    # 2. 兜底匹配带明确行政边界词的乡镇/街道（避免误把普通动词“乡/镇”或“全家参加城乡”抽出来）
    for m in re.finditer(
        r"(?:^|[，,。；;：:\s-]|居住在|住在|家在|户籍|位于)([\u4e00-\u9fa5]{2,7}?(?:街道办事处|民族乡|畲族乡|乡|镇|街道))",
        text,
    ):
        cand = m.group(1).strip()
        if cand not in _TOWN_STOPWORDS and not any(
            w in cand for w in ("村里", "乡镇", "补助", "政策", "参加", "城乡", "医保", "居民")
        ):
            return cand
    return None


def extract_region(text: str) -> str | None:
    """从文本中识别家庭所在区域。

    仅命中唯一区县且不与市名冲突时返回区县，唯一市名返回市；出现多个区域或仅提到江西省时归为“江西省”，无信息返回 None。
    """
    districts = [name for name in DISTRICT_CITY if name in text]
    cities = [name for name in CITY_DISTRICTS if name in text]
    if len(districts) == 1 and all(city == DISTRICT_CITY[districts[0]] for city in cities):
        return districts[0]
    if not districts and len(cities) == 1:
        return cities[0]
    if "江西省" in text or districts or cities:
        return "江西省"
    return None


_ADDRESS_PREFIX = re.compile(r"^(?:住址|家庭地址|家庭住址|户籍地址|地址)[：:]\s*|^(?:户籍(?:在|为)?|住在|家住|家在|居住(?:在|于)?|现居)\s*")
_PROVINCE_PREFIX = re.compile(r"^([\u4e00-\u9fa5]{2,8}(?:省|自治区))")


def extract_household_address(text: str) -> str | None:
    """从自然语言地址描述中抽取家庭所属区域。

    会跳过“不在/不是”等否定表述，以及就医、务工、上学等非居住地描述；识别不到时返回 None。
    """
    for clause in re.split(r"[，,。；;\n]", text):
        clause = clause.strip()
        prefix = _ADDRESS_PREFIX.match(clause)
        address = clause[prefix.end():] if prefix else clause
        if not address or re.match(r"不在|不是|并非|没有", address):
            continue
        province = _PROVINCE_PREFIX.match(address)
        if province and province[1] != "江西省":
            if prefix or address == province[1]:
                return province[1]
            continue
        region = extract_region(address)
        if prefix and region:
            return region
        local_address = address.removeprefix("江西省").lstrip("-—· ")
        if region and (address.startswith(region) or local_address.startswith((region, *CITY_DISTRICTS))) and not re.search(r"就医|住院|务工|就业|打工|政策|咨询|上学", address):
            return region
    return None


def normalize_scope(scope: str) -> str:
    """统一政策适用范围文本的写法。

    省级写法统一为“江西省”，并去掉多余省前缀、处理别名；无法识别时原样返回去空格后的文本。
    """
    scope = scope.strip()
    if scope in PROVINCE_SCOPES:
        return "江西省"
    prefix_removed = scope.removeprefix("江西省")
    region = extract_region(prefix_removed)
    if region and region != "江西省" and prefix_removed in (
        region, DISTRICT_CITY.get(region, "") + region,
    ):
        return region
    return ALIASES.get(prefix_removed, prefix_removed)


def region_verdict(
    family_region: str | None,
    scopes: list[str],
    *,
    family_town: str | None = None,
    issue_region: str | None = None,
) -> str:
    """判定家庭地区是否落入政策适用范围，返回三值 TRUE/FALSE/UNKNOWN。

    family_region 为家庭所属区域，scopes 为政策适用范围（可多项、可含乡镇）；
    family_town 用于乡镇级核验，issue_region 为政策发文/所属地区，用于判定乡镇归属。
    """
    family = normalize_scope(family_region or "")
    raw_parts = [
        part.strip()
        for scope in scopes
        for part in SCOPE_SEPARATOR.split(scope or "")
        if part.strip()
    ]
    town_parts = [p for p in raw_parts if is_town_scope(p)]
    area_parts = {normalize_scope(p) for p in raw_parts if not is_town_scope(p)}
    known_regions = DISTRICT_CITY.keys() | CITY_DISTRICTS.keys()
    if family and family != "江西省" and _PROVINCE_PREFIX.fullmatch(family) and family not in area_parts:
        return "FALSE"

    # 若政策明确限定了具体乡镇/街道/林场，执行严格的乡镇级核验，防止跨乡或跨县串用
    if town_parts:
        parent_areas = {a for a in area_parts if a and a != "江西省"}
        if issue_region:
            norm_issue = normalize_scope(issue_region)
            if norm_issue and norm_issue != "江西省":
                parent_areas.add(norm_issue)

        # 1. 跨县拦截：若家庭所在区县与该乡镇政策的所属区县不一致，直接 FALSE
        if parent_areas:
            if not family or family == "江西省":
                return "UNKNOWN"
            if family in CITY_DISTRICTS and family not in parent_areas and any(
                DISTRICT_CITY.get(parent) == family for parent in parent_areas
            ):
                return "UNKNOWN"
            if family in known_regions and family not in parent_areas and DISTRICT_CITY.get(family) not in parent_areas:
                return "FALSE"

        norm_allowed_towns = {normalize_town(t) for t in town_parts if normalize_town(t)}
        norm_fam_town = normalize_town(family_town or "")
        if not norm_fam_town and family_region and is_town_scope(family_region):
            norm_fam_town = normalize_town(family_region)

        # 2. 若家庭明确提供了乡镇/街道：在白名单内才 TRUE，不在白名单内严格 FALSE
        if norm_fam_town:
            if norm_fam_town in norm_allowed_towns:
                return "TRUE"
            return "FALSE"

        # 3. 若家庭仅提供了区县（未提供乡镇）：
        #    仅当政策适用范围同时显式包含该区县全境（如 "余江区,春涛镇,..."）时返回 TRUE；
        #    否则返回 UNKNOWN（待核实所在乡镇），绝不误判为全县通用！
        if family and family in area_parts:
            return "TRUE"
        return "UNKNOWN"

    if not family:
        return "UNKNOWN"
    allowed = area_parts
    if family in allowed or (
        "江西省" in allowed and (family == "江西省" or family in known_regions)
    ) or DISTRICT_CITY.get(family) in allowed:
        return "TRUE"
    if family == "江西省" or any(DISTRICT_CITY.get(scope) == family for scope in allowed):
        return "UNKNOWN"
    if family in known_regions and allowed and allowed <= known_regions:
        return "FALSE"
    return "UNKNOWN"


def is_province_scope(scopes: list[str]) -> bool:
    """判断给定范围列表中是否包含省级（江西省）范围。"""
    return any(normalize_scope(scope) == "江西省" for scope in scopes)
