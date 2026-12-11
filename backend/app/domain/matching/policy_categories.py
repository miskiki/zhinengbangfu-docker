"""帮扶类型 15 类唯一事实源：常量、别名归一与顺序定义。

中文说明：全系统帮扶类型只允许来自本模块。任何模块需要判断或展示帮扶类型，
都必须 import 本模块，禁止再硬编码字符串，尤其是禁止使用不在政策文件 15 类内的
兜底标签。
"""

from typing import Optional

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
