"""帮扶类型 15 类唯一事实源：常量、别名归一与顺序定义。

中文说明：全系统帮扶类型只允许来自本模块。任何模块需要判断或展示帮扶类型，
都必须 import 本模块，禁止再硬编码字符串，尤其是禁止使用不在政策文件 15 类内的
兜底标签。
"""

import re
from typing import Any, Iterable, Optional

# 顺序即展示顺序（推荐表按此排序），不可增删改
POLICY_CATEGORIES: tuple[str, ...] = (
    "综合保障",
    "产业帮扶",
    "健康帮扶",
    "就业帮扶",
    "其他教育帮扶",
    "因灾救助",
    "义务教育保障",
    "公益岗位帮扶",
    "住房安全保障",
    "金融帮扶",
    "生产生活条件改善",
    "饮水安全保障",
    "社会帮扶",
    "基础设施建设",
    "搬迁",
)

CATEGORY_SET: frozenset[str] = frozenset(POLICY_CATEGORIES)

# 开发式帮扶四类：与劳动力发挥直接相关，规则 2/3 以此判定
DEVELOPMENT_CATEGORIES: frozenset[str] = frozenset(
    {"产业帮扶", "就业帮扶", "公益岗位帮扶", "金融帮扶"}
)

# 空分类标记：空串表示"待补分类"，由前端显示为占位文案，绝不使用非法兜底标签
UNCLASSIFIED_LABEL: str = ""

# 外部数据方言 -> 标准 15 类。
# 只增不改；每次新增需在注释中写明来源数据源与列名。
CATEGORY_ALIASES: dict[str, str] = {
    # 海南户表 主要帮扶措施列（A47 教育帮扶）
    "教育帮扶": "其他教育帮扶",
    # 常见口语/简称
    "产业": "产业帮扶",
    "产业扶贫": "产业帮扶",
    "就业": "就业帮扶",
    "就业创业": "就业帮扶",
    "健康": "健康帮扶",
    "医疗": "健康帮扶",
    "教育": "其他教育帮扶",
    "综合": "综合保障",
    "兜底保障": "综合保障",
    "住房": "住房安全保障",
    "住房安全": "住房安全保障",
    "饮水": "饮水安全保障",
    "饮水安全": "饮水安全保障",
    "金融": "金融帮扶",
    "信贷": "金融帮扶",
    "公益岗": "公益岗位帮扶",
    "公益性岗位": "公益岗位帮扶",
    "因灾": "因灾救助",
    "救灾": "因灾救助",
}

_ORDER_MAP: dict[str, int] = {cat: i for i, cat in enumerate(POLICY_CATEGORIES)}


def normalize_category(value: Optional[str]) -> Optional[str]:
    """把任意方言值归一到标准 15 类；无法归一返回 None。

    规则：先去空白；命中 15 类原文直接返回；命中别名表返回标准值；
    其余（含空串及任何不在 15 类内的非法兜底词）一律返回 None，由调用方决定如何标记。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text in CATEGORY_SET:
        return text
    return CATEGORY_ALIASES.get(text)


def is_valid_category(value: Optional[str]) -> bool:
    """判断是否为标准 15 类之一（不做别名归一）。"""
    return value in CATEGORY_SET if value is not None else False


def order_index(category: str) -> int:
    """返回分类在 15 类中的展示顺序；未知分类返回末尾（len）。"""
    return _ORDER_MAP.get(category, len(POLICY_CATEGORIES))


_PATH_SPLIT_RE = re.compile(r"\s*(?:>>|>|→|＞)\s*")
_PLACEHOLDER_LEVELS = frozenset({"无", "-", "--", "通用", "空", "不限", "暂无"})


def _append_clean_level(path: list[str], raw_val: Any) -> None:
    """把单个或多个以 > / → 分隔的分类节点清洗并去重追加到多级分类路径。"""
    if raw_val is None:
        return
    if isinstance(raw_val, (list, tuple)):
        for item in raw_val:
            _append_clean_level(path, item)
        return
    txt = re.sub(r"[\r\n]+", "", str(raw_val)).strip()
    if not txt:
        return
    for seg in _PATH_SPLIT_RE.split(txt):
        s = seg.strip()
        if not s or s in _PLACEHOLDER_LEVELS:
            continue
        # 避免相邻重复层级（如 医疗救助 > 医疗救助），保留有效逐级路径
        if path and path[-1] == s:
            continue
        if s not in path:
            path.append(s)


def extract_policy_category_path(
    pm: Any = None,
    pmv: Any = None,
    *,
    category_1: Optional[str] = None,
    category_2: Optional[str] = None,
    category_3: Optional[str] = None,
    extra_levels: Optional[Iterable[Any]] = None,
) -> list[str]:
    """构建政策逐级分类路径（一级 → 二级 → 三级 → 未来四级/五级…）。

    兼容当前三列结构（category_1/2/3）与未来扩展列（category_4/5 或 dimension_tags.category_path / extra_categories），
    输出归一化、去重后的有序层级列表。
    """
    raw_c1 = category_1 if category_1 is not None else getattr(pm, "category_1", None)
    raw_c2 = category_2 if category_2 is not None else getattr(pm, "category_2", None)
    raw_c3 = category_3 if category_3 is not None else getattr(pm, "category_3", None)

    path: list[str] = []
    norm_c1 = normalize_category(raw_c1) or (str(raw_c1).strip() if raw_c1 else "")
    _append_clean_level(path, norm_c1)
    _append_clean_level(path, raw_c2)
    _append_clean_level(path, raw_c3)

    # 兼容未来模型或扩展表新增的四级、五级及以上分类属性
    if pm is not None:
        for attr in ("category_4", "category_5", "category_6", "category_path"):
            val = getattr(pm, attr, None)
            if val:
                _append_clean_level(path, val)

    dim_tags = getattr(pmv, "dimension_tags", None) if pmv is not None else None
    if isinstance(dim_tags, dict):
        for key in ("category_path", "category_4", "category_5", "category_6", "extra_categories"):
            val = dim_tags.get(key)
            if val:
                _append_clean_level(path, val)

    if extra_levels:
        for lv in extra_levels:
            _append_clean_level(path, lv)

    return path


def format_category_path(category_path: Optional[Iterable[str]], sep: str = " > ") -> str:
    """把多级分类路径格式化为可读面包屑字符串（如「产业帮扶 > 种植业 > 油茶」）。"""
    parts = [str(p).strip() for p in (category_path or []) if str(p or "").strip()]
    return sep.join(parts)


def score_category_path_match(
    category_path: list[str],
    query_terms: Iterable[str],
    inferred_level1: set[str],
) -> tuple[float, int]:
    """按「一级 → 二级 → 三级 → 四级 → 五级+」逐级递进打分，返回 (累计分类分, 最深命中层级)。

    - 第 1 级命中推断大类：+3.2；
    - 第 2/3/4/5+ 级命中查询/意愿词：越深越精准，基础分递增（2.0 / 2.8 / 3.4 / 3.8）；
    - 连续逐级命中（如一级与二级或二三级同时命中）额外给予层级链条加权（每增一级 +0.8），
      确保从大类到细项逐级贴合的政策自然排在前面，且未来扩展至 4/5 级无需改代码。
    """
    if not category_path:
        return 0.0, 0

    terms = [str(t).strip() for t in query_terms if str(t or "").strip()]
    level_weights = (3.2, 2.0, 2.8, 3.4, 3.8)
    total = 0.0
    matched_levels = 0
    deepest_level = 0

    for idx, node in enumerate(category_path):
        level_no = idx + 1
        weight = level_weights[idx] if idx < len(level_weights) else level_weights[-1]
        hit = False
        if idx == 0:
            norm_l1 = normalize_category(node)
            hit = bool(norm_l1 and norm_l1 in inferred_level1)
        else:
            for t in terms:
                if t == node or (len(t) >= 2 and (t in node or (len(node) >= 2 and node in t))):
                    hit = True
                    break
        if hit:
            total += weight
            matched_levels += 1
            deepest_level = level_no

    if matched_levels >= 2:
        total += (matched_levels - 1) * 0.8
    return round(total, 2), deepest_level
