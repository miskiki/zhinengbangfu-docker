"""集中维护政策业务字段注册表，并提供表头/样本值识别与行级自然语言摘要生成。

中文说明：字段注册表是解析、规则编译、导出共用的唯一事实来源；新增业务字段时只改这里，
其余模块通过规范化键读取，避免各处硬编码表头造成口径漂移。
"""
import re
from typing import Any, Optional
from unicodedata import normalize

from app.domain.matching.policy_categories import POLICY_CATEGORIES

# 31项标准业务字段注册表（支持异构表头同义词、简称与值特征自动识别）
# 说明：exact 为表头精确同义词，keywords 为包含式模糊匹配词，两者共同参与列映射打分。
CANONICAL_BUSINESS_REGISTRY: dict[str, dict[str, Any]] = {
    "year": {
        "label": "年份",
        "exact": ["年份", "年度", "政策年份", "执行年度", "实施年份"],
        "keywords": ["年份", "年度"],
    },
    "issue_region": {
        "label": "政策所属行政区域",
        "exact": ["政策所属行政区域", "所属行政区域", "发布地区", "所属地区", "行政区划", "县区", "地区"],
        "keywords": ["所属行政区域", "所属地区", "行政区划"],
    },
    "policy_name": {
        "label": "政策名称",
        "exact": ["政策名称", "措施名称", "项目名称", "帮扶措施名称", "补贴项目", "事项名称", "政策条目", "帮扶项目", "项目", "措施", "政策措施"],
        "keywords": ["政策名称", "措施名称", "补贴项目", "事项名称"],
    },
    "doc_title_and_no": {
        "label": "政策文件名称及文号",
        "exact": ["政策文件名称及文号", "文件名称及文号", "政策依据", "文件依据", "发文字号", "文件名称", "文号"],
        "keywords": ["文件名称及文号", "文件名称", "文号", "政策依据"],
    },
    "applicable_region": {
        "label": "政策适用范围",
        "exact": ["政策适用范围", "适用范围", "适用地区", "实施范围", "覆盖范围", "适用区域", "覆盖地区", "实施区域", "政策覆盖地区"],
        "keywords": ["适用范围", "适用地区", "适用区域", "实施范围"],
    },
    "policy_attribute": {
        "label": "政策属性",
        "exact": ["政策属性", "属性", "政策性质", "普惠或倾斜", "政策类型属性"],
        "keywords": ["政策属性", "普惠", "倾斜"],
    },
    "target_group": {
        "label": "政策适用对象",
        "exact": ["政策适用对象", "适用对象", "扶持对象", "保障对象", "受益对象", "补助对象", "享受对象", "适用人群", "救助对象", "申领对象", "申请对象", "服务对象", "受助群体", "对象范围"],
        "keywords": ["适用对象", "扶持对象", "保障对象", "补助对象", "适用人群"],
    },
    "category_1": {
        "label": "政策一级分类",
        "exact": ["政策一级分类", "一级分类", "帮扶类型", "帮扶类别", "政策大类", "政策分类", "业务类别"],
        "keywords": ["一级分类", "帮扶类型", "帮扶类别", "政策大类"],
    },
    "category_2": {
        "label": "政策二级分类",
        "exact": ["政策二级分类", "二级分类", "政策子类", "帮扶子项", "二级类别"],
        "keywords": ["二级分类", "政策子类", "二级类别"],
    },
    "category_3": {
        "label": "政策三级分类",
        "exact": ["政策三级分类", "三级分类", "细分类别", "具体细项", "三级类别"],
        "keywords": ["三级分类", "三级类别", "细分类别"],
    },
    "category_4": {
        "label": "政策四级分类",
        "exact": ["政策四级分类", "四级分类", "四级类别", "细化子项", "四级细项"],
        "keywords": ["四级分类", "四级类别", "四级细项"],
    },
    "category_5": {
        "label": "政策五级分类",
        "exact": ["政策五级分类", "五级分类", "五级类别", "最细分类", "五级细项"],
        "keywords": ["五级分类", "五级类别", "五级细项"],
    },
    "policy_content": {
        "label": "政策内容",
        "exact": ["政策内容", "主要内容", "措施内容", "帮扶内容", "政策摘要", "具体内容", "内容描述"],
        "keywords": ["政策内容", "主要内容", "措施内容", "帮扶内容"],
    },
    "eligibility_condition": {
        "label": "政策适用条件",
        "exact": ["政策适用条件", "适用条件", "申请条件", "资格条件", "认定条件", "享受条件", "准入条件", "申报条件", "申领条件", "申请资格", "申领资格", "准入要求", "申报要求", "资格要求"],
        "keywords": ["适用条件", "申请条件", "资格条件", "认定条件", "享受条件"],
    },
    "support_method": {
        "label": "帮扶方式",
        "exact": ["帮扶方式", "支持方式", "救助方式", "补助方式", "兑现方式"],
        "keywords": ["帮扶方式", "支持方式", "补助方式"],
    },
    "subsidy_standard": {
        "label": "补贴标准/元",
        "exact": ["补贴标准/元", "补贴标准", "补助标准", "资助标准", "发放标准", "保障标准", "补贴金额", "资助额度", "补助金额", "补助额度", "补助金额/元", "补贴金额/元"],
        "keywords": ["补贴标准", "补助标准", "资助标准", "发放标准", "补贴金额"],
    },
    "subsidy_unit": {
        "label": "补贴单位",
        "exact": ["补贴单位", "计量单位", "补助单位", "单位"],
        "keywords": ["补贴单位", "补助单位", "计量单位"],
    },
    "subsidy_cycle": {
        "label": "补贴周期",
        "exact": ["补贴周期", "发放周期", "补助周期", "发放频次", "周期"],
        "keywords": ["补贴周期", "发放周期", "补助周期", "发放频次"],
    },
    "max_limit": {
        "label": "最高限额/元",
        "exact": ["最高限额/元", "最高限额", "封顶线", "补贴上限", "最高补助", "上限金额"],
        "keywords": ["最高限额", "封顶线", "补贴上限", "上限"],
    },
    "beneficiary_households": {
        "label": "享受户数",
        "exact": ["享受户数", "惠及户数", "覆盖户数"],
        "keywords": ["享受户数", "惠及户数"],
    },
    "beneficiary_persons": {
        "label": "享受人数",
        "exact": ["享受人数", "惠及人数", "覆盖人数"],
        "keywords": ["享受人数", "惠及人数"],
    },
    "benefit_category": {
        "label": "受益类别",
        "exact": ["受益类别", "受益类型", "增收减支类别", "效益类别"],
        "keywords": ["受益类别", "受益类型"],
    },
    "issuer_department": {
        "label": "政策制定主体部门",
        "exact": ["政策制定主体部门", "制定部门", "发文部门", "出台部门", "主管部门"],
        "keywords": ["制定主体", "制定部门", "发文部门"],
    },
    "valid_from": {
        "label": "政策生效日期",
        "exact": ["政策生效日期", "生效日期", "开始日期", "执行起始日期", "生效时间"],
        "keywords": ["生效日期", "生效时间", "起始日期"],
    },
    "valid_to": {
        "label": "政策失效日期",
        "exact": ["政策失效日期", "失效日期", "截止日期", "到期日期", "失效时间"],
        "keywords": ["失效日期", "失效时间", "截止日期"],
    },
    "implement_department": {
        "label": "政策实施部门",
        "exact": ["政策实施部门", "实施部门", "经办部门", "责任部门", "执行部门", "办理部门"],
        "keywords": ["实施部门", "经办部门", "责任部门", "办理部门"],
    },
    "application_workflow": {
        "label": "申领流程",
        "exact": ["申领流程", "办理流程", "申请流程", "申报程序", "经办流程", "办理方式"],
        "keywords": ["申领流程", "办理流程", "申请流程", "申报程序"],
    },
    "contact_org_person": {
        "label": "政策联系单位/联系人",
        "exact": ["政策联系单位/联系人", "联系单位", "联系人", "经办人", "咨询单位"],
        "keywords": ["联系单位", "联系人"],
    },
    "contact_phone": {
        "label": "联系电话",
        "exact": ["联系电话", "咨询电话", "办公电话", "联系方式"],
        "keywords": ["联系电话", "咨询电话", "联系方式"],
    },
    "labor_capacity_type": {
        "label": "适用劳动能力类型",
        "exact": ["适用劳动能力类型", "劳动能力类型", "劳动能力", "劳动力类型", "劳动能力要求", "就业能力", "劳动能力限制"],
        "keywords": ["劳动能力", "劳动力类型"],
    },
    "health_status": {
        "label": "适用健康状况",
        "exact": ["适用健康状况", "健康状况", "健康条件", "身体状况", "疾病残疾状况", "健康要求", "身体条件"],
        "keywords": ["健康状况", "健康条件", "身体状况"],
    },
    "labor_age_range": {
        "label": "适用劳动力年龄",
        "exact": ["适用劳动力年龄", "劳动力年龄", "适用年龄", "年龄范围", "年龄要求", "年龄区间", "年龄", "年龄限制", "申领年龄"],
        "keywords": ["劳动力年龄", "适用年龄", "年龄范围", "年龄区间"],
    },
    "poverty_cause_type": {
        "label": "适用致贫返贫类型",
        "exact": ["适用致贫返贫类型", "致贫返贫类型", "致贫原因", "风险类型", "返贫风险类型", "致贫类型", "返贫原因", "致贫风险", "返贫致贫原因"],
        "keywords": ["致贫返贫", "致贫原因", "风险类型", "致贫类型"],
    },
}

# 说明：命中的列会被标记为忽略并给出原因，避免序号、哈希、备注等辅助列被误当成业务条件。
# 明确排除的非业务/辅助/溯源元数据列特征
NON_BUSINESS_PATTERNS: list[tuple[str, str]] = [
    (r"^【补充】", "补充溯源/合表元数据列（仅用于原件出处追溯，不参与业务资格映射）"),
    (r"^(序号|行号|编号|id|index|row_id|seq)$", "纯序号/主键索引列（无政策业务语义）"),
    (r"(去重键|hash|md5|sha256|指纹)", "数据去重哈希列（技术处理字段）"),
    (r"(数据来源文件|来源url|出处路径|抓取时间|入库时间|更新时间)", "数据采集轨迹列（保留在溯源记录中，不作为业务条件）"),
    (r"^(备注|说明|附注|备注说明)$|(核实状态|内部备注|拆分说明)", "台账内部整理备注列（非政策本体业务条款）"),
]


class SmartFieldRecognizer:
    """按列标题及样本内容识别政策表业务字段。"""
    # 说明：本类只做“识别与描述”，不改写原始数据；无法确定的列会降级为扩展业务字段。

    @staticmethod
    def _normalize_header(header: str) -> str:
        """把表头做 NFKC 归一化并去除空白、转小写，消除全角/半角与空格差异。"""
        return re.sub(r"\s+", "", normalize("NFKC", header)).lower()

    @classmethod
    def header_candidates(cls, header: str) -> tuple[Optional[str], Optional[str]]:
        """返回 (精确匹配键, 关键词匹配键)；命中非业务列模式时两者均为 None。"""
        if cls._check_non_business(header):
            return None, None
        normalized = cls._normalize_header(header)
        for key, spec in CANONICAL_BUSINESS_REGISTRY.items():
            # 精确同义词优先匹配，确保“政策名称”等标准表头不会被模糊规则抢占。
            if any(normalized == cls._normalize_header(alias) for alias in spec["exact"]):
                return key, None

        matches = [
            (len(keyword), key)
            for key, spec in CANONICAL_BUSINESS_REGISTRY.items()
            for keyword in spec["keywords"]
            if keyword in normalized
        ]
        best_length = max((length for length, _ in matches), default=0)
        best_keys = {key for length, key in matches if length == best_length}
        # 多个关键词命中时取最长者；若最长关键词对应多个字段则视为歧义，不返回结果。
        return None, next(iter(best_keys)) if len(best_keys) == 1 else None

    @classmethod
    def analyze_columns(
        cls, headers: list[Optional[str]], sample_rows: list[list[Any]]
    ) -> dict[str, Any]:
        """分析全部列，返回业务列、忽略列及列索引到标准字段的映射，供解析器组装数据。"""
        business_columns: list[dict[str, Any]] = []
        ignored_columns: list[dict[str, Any]] = []
        col_index_to_canonical: dict[int, str] = {}

        clean_headers = [str(header or "").strip() for header in headers]
        candidates = [cls.header_candidates(header) for header in clean_headers]
        used_canonicals: set[str] = set()
        # 全表按证据强度匹配，避免前面的模糊列占用后面的明确字段。
        for level in (0, 1):
            for idx, pair in enumerate(candidates):
                key = pair[level]
                if key and key not in used_canonicals:
                    col_index_to_canonical[idx] = key
                    used_canonicals.add(key)

        inferred_columns: dict[str, list[int]] = {}
        for idx, header in enumerate(clean_headers):
            if not header or any(candidates[idx]) or cls._check_non_business(header):
                continue
            values = cls._sample_values(sample_rows, idx)
            # 对既无表头线索也未被排除的列，尝试用样本值特征推断字段类型。
            key = cls._infer_from_values(values)
            if key and key not in used_canonicals:
                inferred_columns.setdefault(key, []).append(idx)
        for key, indexes in inferred_columns.items():
            # 仅当该字段只对应唯一一列时才采用值推断结果，多列同型时无法确定归属。
            if len(indexes) == 1:
                col_index_to_canonical[indexes[0]] = key

        for idx, header in enumerate(clean_headers):
            reason = cls._check_non_business(header) if header else "表头为空白"
            key = col_index_to_canonical.get(idx)
            # 未映射且整列无样本数据的空白列，同样归入忽略列并注明原因。
            if not reason and not key and not cls._sample_values(sample_rows, idx):
                reason = "未映射字段且样本数据为空"
            if reason:
                ignored_columns.append(
                    {"col_index": idx, "raw_header": header or f"未命名列_{idx + 1}", "reason": reason}
                )
                continue
            if key:
                label = CANONICAL_BUSINESS_REGISTRY[key]["label"]
            else:
                # 无法映射但有数据的列保留为扩展业务字段，避免丢失可能的业务信息。
                key = f"ext_business_{idx + 1}"
                label = f"扩展业务字段({header})"
                col_index_to_canonical[idx] = key
            business_columns.append(
                {"col_index": idx, "raw_header": header, "canonical_key": key, "label": label}
            )

        return {
            "total_columns": len(headers),
            "recognized_business_count": len(business_columns),
            "ignored_non_business_count": len(ignored_columns),
            "business_columns": business_columns,
            "ignored_columns": ignored_columns,
            "col_index_to_canonical": col_index_to_canonical,
            "template_type": f"政策表格（共{len(headers)}列）",
        }

    @staticmethod
    def _sample_values(rows: list[list[Any]], index: int) -> list[str]:
        """抽取某列在样本行中的非空文本值，用于值特征推断与空列判断。"""
        return [
            str(row[index]).strip()
            for row in rows
            if index < len(row) and row[index] is not None and str(row[index]).strip()
        ]

    @classmethod
    def _check_non_business(cls, header: str) -> Optional[str]:
        """命中非业务列模式时返回忽略原因，否则返回 None。"""
        h_lower = header.lower()
        for pattern, reason in NON_BUSINESS_PATTERNS:
            if re.search(pattern, h_lower):
                return reason
        return None

    @staticmethod
    def _infer_from_values(values: list[str]) -> Optional[str]:
        """依据样本值特征推断字段：要求所有有效样本都符合同一模式，避免误判。"""
        if not values:
            return None
        patterns = {
            "policy_attribute": r"普惠(?:政策)?|倾斜(?:政策)?",
            "category_1": "|".join(POLICY_CATEGORIES),
            "target_group": r"(?:防止返贫监测对象|监测对象|脱贫人口|脱贫户|低保对象|低保户|特困人员|残疾人|一般农户)(?:[、，,/ ]+(?:防止返贫监测对象|监测对象|脱贫人口|脱贫户|低保对象|低保户|特困人员|残疾人|一般农户))*",
            "subsidy_standard": r"\d+(?:\.\d+)?\s*元(?:[/／](?:人|户|亩|年|月|次))*",
        }
        if len(values) >= 2:
            patterns.update({
                "labor_age_range": r"\d{1,3}岁(?:及?以上|及?以下|至\d{1,3}岁)|\d{1,3}[-－—~～至]\d{1,3}岁",
                "labor_capacity_type": r"普通劳动力|技能劳动力|弱劳动力(?:或半劳动力)?|半劳动力|丧失劳动力|无劳动力",
                "poverty_cause_type": r"因(?:病|残|灾|学)致贫|因(?:病|残|灾|学)返贫",
            })
        # “不限/无限制/全部”这类占位值不参与推断，否则会把自由文本列误判成受枚举约束的字段。
        informative = [value for value in values if value not in ("不限", "无限制", "全部")]
        for key, pattern in patterns.items():
            if informative and all(re.fullmatch(pattern, value) for value in informative):
                return key
        return None

    @classmethod
    def build_natural_row_summary(
        cls,
        *,
        file_name: str,
        sheet_name: str,
        row_number: int,
        total_columns: int,
        business_data: dict[str, Any],
        raw_all_fields: dict[str, Any],
        ignored_headers: list[str],
    ) -> str:
        """
        将Excel的Sheet + 行号 + 全部原始列（如39列）用清晰的自然语言总结展示，
        解决暂时未挂接第33列外部Word/PDF母文件时的原文溯源可读性问题。
        补充：把上述要素串成行级自然语言摘要，供复核人员快速了解该行政策的对象、条件与标准。
        """
        policy_name = business_data.get("policy_name") or "未命名政策措施"
        region = (
            business_data.get("applicable_region")
            or business_data.get("issue_region")
            or "江西省相关地区"
        )
        year = business_data.get("year") or "现行年度"
        doc_no = business_data.get("doc_title_and_no") or "未注明具体文号"
        cat_parts = [
            x
            for x in [
                business_data.get("category_1"),
                business_data.get("category_2"),
                business_data.get("category_3"),
            ]
            if x
        ]
        cat_str = " / ".join(cat_parts) if cat_parts else ""
        attr = business_data.get("policy_attribute") or "普惠/常规帮扶"
        target = business_data.get("target_group") or "符合条件的帮扶对象"
        cond = business_data.get("eligibility_condition") or "按政策文件规定核验"
        content = business_data.get("policy_content") or "详见具体措施条款"

        std = business_data.get("subsidy_standard")
        unit = business_data.get("subsidy_unit") or ""
        cycle = business_data.get("subsidy_cycle") or ""
        max_lim = business_data.get("max_limit")
        if std:
            std_str = f"{std}{unit if unit and not str(std).endswith(unit) else ''}"
            if cycle:
                std_str += f"（周期：{cycle}）"
            if max_lim:
                std_str += f"，最高限额：{max_lim}元"
        else:
            std_str = "原表未单列固定金额数值（以政策内容描述或实际核定为准）"

        dims = []
        if business_data.get("labor_capacity_type"):
            dims.append(f"适用劳动能力为「{business_data['labor_capacity_type']}」")
        if business_data.get("health_status"):
            dims.append(f"适用健康状况为「{business_data['health_status']}」")
        if business_data.get("labor_age_range"):
            dims.append(f"适用劳动力年龄区间为「{business_data['labor_age_range']}」")
        if business_data.get("poverty_cause_type"):
            dims.append(f"适用致贫返贫类型为「{business_data['poverty_cause_type']}」")
        dim_sentence = "；".join(dims) if dims else "未设置特殊健康、年龄或致贫类型硬性限制"

        # 提取补充溯源列中的有用信息进行自然语言说明
        supp_notes = []
        for k, v in raw_all_fields.items():
            if v is None or str(v).strip() == "":
                continue
            if "数据来源文件" in k or "来源URL" in k:
                supp_notes.append(f"原始台账登记出处为《{v}》")
            elif "政策层级" in k:
                supp_notes.append(f"政策层级标识为「{v}」")
            elif "政策编号" in k:
                supp_notes.append(f"内部台账编号「{v}」")
            elif "核实状态" in k:
                supp_notes.append(f"台账核实标注：「{v}」")
            elif "备注" in k:
                supp_notes.append(f"台账备注：「{v}」")

        non_empty_count = sum(
            1 for v in raw_all_fields.values() if v is not None and str(v).strip() != ""
        )

        # 摘要固定按“定位—核心政策—对象条件—内容标准”四段输出，便于人工快速核对。
        summary_lines = [
            f"【原件定位】本条目溯源自上传文件《{file_name}》的工作表「{sheet_name}」第 {row_number} 行（原始表共 {total_columns} 列，该行非空单元格 {non_empty_count} 项；系统已自动提取有效业务字段并过滤 {len(ignored_headers)} 项非业务辅助列）。",
            f"【核心政策】该措施为 {year} 年度面向「{region}」实施的《{policy_name}》，归属分类为「{cat_str}」（政策属性：{attr}），依据文件/文号为：{doc_no}。",
            f"【对象与条件】政策适用对象为：{target}；具体适用条件要求：{cond}。多维标签画像约束：{dim_sentence}。",
            f"【内容与标准】政策核心内容为：{content}。补贴/支持标准：{std_str}。",
        ]
        if supp_notes:
            summary_lines.append(f"【台账溯源附注】{'；'.join(supp_notes[:5])}（外部独立 Word/PDF 公文附件接口已预留，当前直接展示原表行级全量信息）。")

        return "\n".join(summary_lines)

