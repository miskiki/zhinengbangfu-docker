"""致贫原因 10 项唯一事实源：常量、别名归一与类别先验。

中文说明：政策文件几乎不写"致贫原因"（实测 96.4% 标注为"无限制"），
因此本模块的 CATEGORY_CAUSE_PRIOR 只作为大模型语义画像的**先验提示**
与模型不可用时的**兜底**，不作为规则 1 的硬性判定依据。
"""

from typing import Optional

# 官方口径，顺序固定
POVERTY_CAUSES: tuple[str, ...] = (
    "因病",
    "因学",
    "因残",
    "因缺劳动力",
    "因务工就业不稳",
    "因自然灾害",
    "因意外事故",
    "因安全住房",
    "因产业失败项目",
    "其他",
)

CAUSE_SET: frozenset[str] = frozenset(POVERTY_CAUSES)

# 方言 -> 官方值。只增不改。
CAUSE_ALIASES: dict[str, str] = {
    # 海南户表 主要致贫返贫风险列
    "缺劳动力": "因缺劳动力",
    "因缺劳力": "因缺劳动力",
    "缺劳力": "因缺劳动力",
    "因产业项目失败": "因产业失败项目",
    "因灾": "因自然灾害",
    # 常见口语
    "因病致贫": "因病",
    "因学致贫": "因学",
    "因残致贫": "因残",
}

# 类别先验（仅用于提示词与降级兜底，不作为规则 1 判定依据）
# 依据：对 342 条明确标注致贫类型的政策做交叉统计得出
CATEGORY_CAUSE_PRIOR: dict[str, tuple[str, ...]] = {
    "因病": ("健康帮扶", "综合保障", "社会帮扶", "住房安全保障"),
    "因学": ("其他教育帮扶", "义务教育保障", "综合保障", "社会帮扶", "就业帮扶"),
    "因残": ("综合保障", "公益岗位帮扶", "健康帮扶", "其他教育帮扶", "社会帮扶", "生产生活条件改善"),
    "因缺劳动力": ("综合保障", "其他教育帮扶", "就业帮扶"),
    "因务工就业不稳": ("就业帮扶",),
    "因自然灾害": ("因灾救助", "综合保障", "住房安全保障"),
    "因意外事故": ("综合保障", "健康帮扶", "社会帮扶", "住房安全保障"),
    "因安全住房": ("住房安全保障", "公益岗位帮扶"),
    "因产业失败项目": ("产业帮扶", "综合保障"),
    "其他": ("综合保障", "就业帮扶", "金融帮扶", "饮水安全保障", "公益岗位帮扶"),
}


def normalize_poverty_cause(value: Optional[str]) -> Optional[str]:
    """把方言致贫原因归一到官方 10 项；无法归一返回 None。

    不在官方口径内的值（如"因安全饮水"）返回 None，由调用方记入 unmapped 告警，
    绝不静默丢弃或强行归入"其他"。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text in CAUSE_SET:
        return text
    return CAUSE_ALIASES.get(text)


def normalize_poverty_cause_list(values: list[str]) -> list[str]:
    """批量归一：去空、去重、保持首次出现顺序。"""
    out: list[str] = []
    for raw in values or []:
        normalized = normalize_poverty_cause(raw)
        if normalized and normalized not in out:
            out.append(normalized)
    return out
