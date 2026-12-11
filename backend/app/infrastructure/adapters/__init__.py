"""外部数据源适配层：只做字段映射与归一，不写库、不缓存。"""

from app.infrastructure.adapters.base import HospitalDataSource, HouseholdDataSource

__all__ = ["HouseholdDataSource", "HospitalDataSource"]
