"""数据源注册表：集中暴露已注册的外部数据源。

中文说明：注册表只在被显式调用时实例化适配器，不触碰任何数据文件。
"""

from typing import Any

from app.infrastructure.adapters.hainan_csv_adapter import HainanCsvAdapter
from app.infrastructure.adapters.hospital_adapter import HospitalAdapter


def get_all_sources() -> list[dict[str, Any]]:
    """返回全部已注册数据源的 probe 摘要。"""
    return [
        HainanCsvAdapter().probe(),
        HospitalAdapter().probe(),
    ]


def get_source(source_id: str):
    """按 source_id 返回适配器实例；未知 id 抛 KeyError。"""
    mapping = {
        "hainan_csv": HainanCsvAdapter,
        "hospital": HospitalAdapter,
    }
    if source_id not in mapping:
        raise KeyError(f"未知数据源：{source_id}")
    return mapping[source_id]()
