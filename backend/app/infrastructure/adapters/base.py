"""外部数据源适配协议。

中文说明：适配器只负责"把外部数据读成内部 DTO"，不写数据库、不落磁盘。
任何 load_* 方法都必须是显式调用才执行，不得在导入模块时触发读取。
"""

from typing import Any, Protocol

from app.schemas.dto import BatchFamilyInput, BatchMemberInput
from app.schemas.external_import import MedicalRecordDTO


class HouseholdDataSource(Protocol):
    """户表 + 成员表数据源协议。"""

    source_id: str

    def probe(self) -> dict[str, Any]:
        """返回字段模型与状态摘要，不读取真实数据。"""
        ...

    def load_households(self) -> list[BatchFamilyInput]:
        """读取并归一化为内部家庭输入列表。"""
        ...

    def load_members(self, household_ids: list[str]) -> dict[str, list[BatchMemberInput]]:
        """按户读取成员列表。"""
        ...


class HospitalDataSource(Protocol):
    """医院调查表数据源协议。"""

    source_id: str

    def probe(self) -> dict[str, Any]:
        """返回字段模型与连接状态。"""
        ...

    def load_medical_records(self, member_ids: list[str]) -> dict[str, MedicalRecordDTO]:
        """按成员读取医疗记录。"""
        ...
