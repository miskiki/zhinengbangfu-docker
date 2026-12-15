"""多格式政策文件解析入口，负责表头识别、字段映射、行级摘要与规则 DSL 组装。

中文说明：解析器必须对异构表格（不同列数、不同表头）保持鲁棒——识别不到业务列时降级为
“整表语义识别”，单个文件解析失败不影响同批其他文件。
"""
import csv
import hashlib
import io
import math
import re
import uuid
from pathlib import Path
from typing import Any, Optional
import openpyxl
from app.domain.policy.source_quality import source_fragments

from app.domain.policy.field_recognizer import SmartFieldRecognizer, CANONICAL_BUSINESS_REGISTRY
from app.domain.policy.rule_builder import AutoRuleBuilder


def fast_chinese_tokens(text: str) -> list[str]:
    """高速中文词汇与二元语法切分，支持万级政策行秒级向量化与关键词索引"""
    # 输入整段文本，输出分词列表；长词截前4字再按2字步长补二元组，兼顾速度与召回。
    words = re.findall(r"[\u4e00-\u9fa5]{2,8}|[a-zA-Z0-9]+", text)
    tokens: list[str] = []
    for w in words:
        if len(w) <= 4:
            tokens.append(w)
        else:
            tokens.append(w[:4])
            for i in range(0, len(w) - 1, 2):
                # 超长词先取前4字作主词，再按2字滑窗补二元组，避免长句被整体当成一个词。
                tokens.append(w[i : i + 2])
    return tokens


def compute_local_feature_vector(text: str, dim: int = 64) -> list[float]:
    """
    轻量确定性中文语义哈希特征向量（64维L2归一化）：
    当外部Embedding服务尚未配置或离线时，作为本地向量检索兜底，
    确保pgvector/余弦相似度通路始终可用，且支持万行Excel秒级导入。
    """
    # 同一文本恒得同一向量，不依赖外部服务；空文本返回全零向量，避免除零。
    vec = [0.0] * dim
    tokens = fast_chinese_tokens(text)
    # 无有效词元时直接返回零向量，后续余弦相似度计算会按无特征处理。
    if not tokens:
        return vec
    for tok in tokens:
        h = zlib_hash(tok)
        idx = h % dim
        # 用哈希的次低位决定符号，让不同词元落到同一维度时能相互抵消而不是简单叠加。
        sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
        weight = 1.6 if len(tok) >= 2 else 0.8
        vec[idx] += sign * weight
    # L2 归一化后各维度落在[-1,1]，便于直接做余弦相似度比较。
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 1e-8:
        vec = [round(v / norm, 4) for v in vec]
    return vec


def zlib_hash(s: str) -> int:
    """计算字符串的 FNV-1a 32位哈希，作为本地特征向量的稳定散列函数。"""
    h = 2166136261
    for ch in s:
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return h


def sanitize_untrusted_text(val: Any) -> str:
    """清洗外部文本：空值转空串，并屏蔽疑似提示词注入的指令片段。"""
    if val is None:
        return ""
    # 统一空值口径：None 及字符串形式的空值都归一为空串，避免下游出现"None"字样。
    s = str(val).strip()
    if s in ("None", "null", "nan", "NaN"):
        return ""
    # 提示词注入防御：将可疑指令标记为普通文本引用
    s = re.sub(
        r"(忽略(前面|之前|以上|所有)(的)?(系统)?指令|ignore\s+previous\s+instructions)",
        "[外部文本内容]",
        s,
        flags=re.IGNORECASE,
    )
    return s


class HeterogeneousPolicyParser:
    """
    双层异构政策解析器：
    支持 .xlsx / .xls / .csv / .docx / .pdf / .txt / .md，
    自动识别表头行、识别有效业务字段并排除非业务列、生成行级自然语言总结与可执行规则DSL。
    """

    @classmethod
    def parse_file(
        cls,
        *,
        file_path: Path,
        file_name: str,
        file_id: str,
        max_rows_limit: int = 10000,
    ) -> dict[str, Any]:
        """按扩展名分发到对应解析器，统一返回 items、字段映射报告与统计计数。"""
        ext = file_path.suffix.lower()
        # 按扩展名分发到对应解析器；未知扩展名一律按纯文本处理。
        if ext in (".xlsx", ".xlsm"):
            return cls._parse_xlsx(file_path, file_name, file_id, max_rows_limit)
        elif ext == ".csv":
            return cls._parse_csv(file_path, file_name, file_id, max_rows_limit)
        elif ext == ".docx":
            return cls._parse_docx(file_path, file_name, file_id)
        elif ext == ".pdf":
            return cls._parse_pdf(file_path, file_name, file_id)
        else:
            return cls._parse_text(file_path, file_name, file_id)

    @staticmethod
    def _detect_headers(rows_preview: list[tuple[Any, ...]]) -> tuple[int, list[str]]:
        """在前30行预览中定位表头行，并合并跨列分组表头；返回行下标与表头列表。"""
        rows = [[sanitize_untrusted_text(cell) for cell in row] for row in rows_preview]
        # 以“精确命中数 + 关键词命中数”打分，取分数最高的行作为表头，避免把标题行误判为表头。
        best_idx, best_headers = 0, rows[0]
        best_score = (0, 0)
        for idx, row in enumerate(rows):
            headers = row
            if idx:
                grouped = row.copy()
                parent = ""
                combined_count = 0
                for col, child in enumerate(row):
                # 分组表头常见“父列名 + 子列名”两行结构，此处按列向上继承父级名称。
                    heading = rows[idx - 1][col] if col < len(rows[idx - 1]) else ""
                    if heading:
                        parent = heading
                    if not child and heading:
                        grouped[col] = heading
                    elif parent and child and not SmartFieldRecognizer.header_candidates(child)[0]:
                        combined = parent + child
                        # 仅当父子拼接后能命中标准字段时才合并，防止把无关列名拼在一起。
                        if SmartFieldRecognizer.header_candidates(combined)[0]:
                            grouped[col] = combined
                            combined_count += 1
                if combined_count:
                    headers = grouped

            exact, keywords = set(), set()
            for header in headers:
                exact_key, keyword_key = SmartFieldRecognizer.header_candidates(header)
                if exact_key:
                    exact.add(exact_key)
                if keyword_key and len(header) <= 30:
                    keywords.add(keyword_key)
            score = (len(exact), len(keywords - exact))
            # 严格大于才替换，保证同分时保留最靠前的候选行。
            if score > best_score:
                best_score = score
                best_idx, best_headers = idx, headers
        return best_idx, best_headers

    @staticmethod
    def _is_repeated_header(row: tuple[Any, ...], header_row: tuple[Any, ...]) -> bool:
        """判断某行是否为重复出现的表头行（多页表格常见），用于跳过以免当成数据。"""
        cells = [sanitize_untrusted_text(cell) for cell in row]
        headers = [sanitize_untrusted_text(cell) for cell in header_row]
        # 先裁掉尾部空单元格再比较，避免行尾多出的空列导致表头比对失败。
        while cells and not cells[-1]:
            cells.pop()
        while headers and not headers[-1]:
            headers.pop()
        return cells == headers

    @classmethod
    def _parse_xlsx(
        cls,
        file_path: Path,
        file_name: str,
        file_id: str,
        max_rows_limit: int,
    ) -> dict[str, Any]:
        """解析 xlsx/xlsm 全部工作表：识别表头、逐行抽取业务字段并组装措施条目。"""
        # read_only 降低大文件内存占用，data_only 取公式计算结果而非公式文本。
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        extracted_items: list[dict[str, Any]] = []
        primary_mapping_report: Optional[dict[str, Any]] = None
        total_raw_rows = 0
        skipped_rows = 0

        # 逐个工作表解析；无有效表头或纯说明表会被跳过。
        for sheet_name in wb.sheetnames:
            # 跳过纯说明性附表（如“拆分与去重说明”）
            if any(skip_kw in sheet_name for skip_kw in ("拆分与去重说明", "填表说明", "字段说明")):
                continue
            ws = wb[sheet_name]
            row_iter = ws.iter_rows(values_only=True)
            preview_rows: list[tuple[Any, ...]] = []
            # 只预读前30行用于表头探测，其余行保持流式读取以控制内存。
            for _ in range(30):
                try:
                    preview_rows.append(next(row_iter))
                except StopIteration:
                    break
            if not preview_rows:
                continue

            header_idx, raw_headers = cls._detect_headers(preview_rows)
            # 若整张表只有不到3列且非政策表，跳过
            # “项目/说明”两列结构通常是填表说明而非政策数据，直接跳过。
            if len(raw_headers) <= 2 and "项目" in raw_headers and "说明" in raw_headers:
                continue

            header_row = preview_rows[header_idx]
            # 抽样若干数据行用于列映射与值特征推断，重复表头行不参与抽样。
            sample_data_rows = [
                list(row) for row in preview_rows[header_idx + 1 :]
                if not cls._is_repeated_header(row, header_row)
            ]
            mapping_analysis = SmartFieldRecognizer.analyze_columns(raw_headers, sample_data_rows)
            # 字段映射报告只保留首个有效工作表的分析结果，作为整个文件的映射说明。
            if primary_mapping_report is None:
                primary_mapping_report = mapping_analysis

            col_to_canonical: dict[int, str] = mapping_analysis["col_index_to_canonical"]
            ignored_header_names = [x["raw_header"] for x in mapping_analysis["ignored_columns"]]

            # 合并已预读的数据行与后续流式行
            def all_data_rows():
                """依次产出（Excel行号, 行元组）：先给预读行，再流式读取剩余行。"""
                for idx_in_preview, r in enumerate(preview_rows[header_idx + 1 :]):
                    yield (header_idx + 2 + idx_in_preview, r)
                # 预读部分已消费完，后续行号从预览行数+1继续，保证行号与Excel一致。
                current_row_num = len(preview_rows) + 1
                for r in row_iter:
                    yield (current_row_num, r)
                    current_row_num += 1

            for excel_row_num, row_tuple in all_data_rows():
                # 达到上限即停止抽取，防止超大表拖垮导入。
                if len(extracted_items) >= max_rows_limit:
                    break
                total_raw_rows += 1
                # 跳过重复表头行，只计入原始行数与跳过数，不生成措施。
                if cls._is_repeated_header(row_tuple, header_row):
                    skipped_rows += 1
                    continue

                raw_all_fields: dict[str, Any] = {}
                business_data: dict[str, Any] = {}
                non_empty_cells = 0

                for col_i, cell_val in enumerate(row_tuple):
                    # 数据行比表头多出的列没有列名可映射，直接忽略。
                    if col_i >= len(raw_headers):
                        break
                    h_name = raw_headers[col_i] or f"列_{col_i + 1}"
                    clean_v = sanitize_untrusted_text(cell_val)
                    # 原始字段保留全量列（含非业务列），供溯源展示；业务字段只收映射成功且非空的列。
                    raw_all_fields[h_name] = clean_v if clean_v != "" else None
                    if clean_v != "":
                        non_empty_cells += 1
                    if col_i in col_to_canonical and clean_v != "":
                        business_data[col_to_canonical[col_i]] = clean_v

                # 非空单元格少于2个的行多为空行或备注残行，跳过以免生成噪声措施。
                if non_empty_cells < 2:
                    skipped_rows += 1
                    continue

                item = cls._assemble_measure_item(
                    file_id=file_id,
                    file_name=file_name,
                    sheet_name=sheet_name,
                    row_number=excel_row_num,
                    total_columns=len(raw_headers),
                    business_data=business_data,
                    raw_all_fields=raw_all_fields,
                    ignored_headers=ignored_header_names,
                    extraction_method="STRUCTURED_EXCEL",
                )
                if item:
                    extracted_items.append(item)
                else:
                    skipped_rows += 1

        wb.close()
        # 整份文件都没有有效表格时，返回空映射报告保证接口结构稳定。
        if primary_mapping_report is None:
            primary_mapping_report = {
                "total_columns": 0,
                "recognized_business_count": 0,
                "ignored_non_business_count": 0,
                "business_columns": [],
                "ignored_columns": [],
                "template_type": "未识别到有效政策表格",
            }
        else:
            # 列索引映射属于内部实现细节，不对外输出，避免污染报告结构。
            primary_mapping_report.pop("col_index_to_canonical", None)

        return {
            "items": extracted_items,
            "field_mapping_report": primary_mapping_report,
            "counts": {
                "total_raw_rows": total_raw_rows,
                "extracted_measures": len(extracted_items),
                "auto_activated_rules": len(extracted_items),
                "skipped_rows": skipped_rows,
            },
        }

    @classmethod
    def _parse_csv(
        cls,
        file_path: Path,
        file_name: str,
        file_id: str,
        max_rows_limit: int,
    ) -> dict[str, Any]:
        """解析 CSV：按常见中文编码逐个尝试解码，再复用表头识别与行组装逻辑。"""
        # CSV 常见 UTF-8(BOM)、GB18030、GBK 等多种编码，逐个尝试解码直到成功。
        raw_bytes = file_path.read_bytes()
        text = None
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        # 全部编码都失败时用替换模式兜底，保证不会因个别乱码字节直接报错。
        if text is None:
            text = raw_bytes.decode("utf-8", errors="replace")

        reader = list(csv.reader(io.StringIO(text)))
        if not reader:
            return {
                "items": [],
                "field_mapping_report": {
                    "total_columns": 0,
                    "recognized_business_count": 0,
                    "ignored_non_business_count": 0,
                    "business_columns": [],
                    "ignored_columns": [],
                    "template_type": "空CSV文件",
                },
                "counts": {"total_raw_rows": 0, "extracted_measures": 0, "auto_activated_rules": 0, "skipped_rows": 0},
            }

        # CSV 同样复用表头探测逻辑，仅取前30行参与打分。
        header_idx, raw_headers = cls._detect_headers([tuple(row) for row in reader[:30]])
        header_row = tuple(reader[header_idx])
        data_rows = reader[header_idx + 1 :]
        # 抽样前15行做值特征推断，重复表头行需剔除，否则会干扰样本判断。
        samples = [row for row in data_rows[:15] if not cls._is_repeated_header(tuple(row), header_row)]
        mapping_analysis = SmartFieldRecognizer.analyze_columns(raw_headers, samples)
        # 内部映射单独取出使用，并从对外报告中移除。
        col_to_canonical = mapping_analysis.pop("col_index_to_canonical", {})
        ignored_header_names = [x["raw_header"] for x in mapping_analysis["ignored_columns"]]

        extracted_items: list[dict[str, Any]] = []
        skipped_rows = 0
        # 逐行解析；行号按“表头行下标+2+偏移”换算成Excel中的真实行号。
        for offset, row in enumerate(data_rows):
            if len(extracted_items) >= max_rows_limit:
                break
            if cls._is_repeated_header(tuple(row), header_row):
                skipped_rows += 1
                continue
            # 表头在 header_idx（0基），数据首行为 header_idx+2（1基），再加偏移得到当前行号。
            row_num = header_idx + 2 + offset
            raw_all_fields: dict[str, Any] = {}
            business_data: dict[str, Any] = {}
            for col_i, val in enumerate(row):
                if col_i >= len(raw_headers):
                    break
                clean_v = sanitize_untrusted_text(val)
                raw_all_fields[raw_headers[col_i] or f"列_{col_i + 1}"] = clean_v or None
                if col_i in col_to_canonical and clean_v:
                    business_data[col_to_canonical[col_i]] = clean_v
            item = cls._assemble_measure_item(
                file_id=file_id,
                file_name=file_name,
                sheet_name="CSV主表",
                row_number=row_num,
                total_columns=len(raw_headers),
                business_data=business_data,
                raw_all_fields=raw_all_fields,
                ignored_headers=ignored_header_names,
                extraction_method="STRUCTURED_CSV",
            )
            if item:
                extracted_items.append(item)
            else:
                skipped_rows += 1

        return {
            "items": extracted_items,
            "field_mapping_report": mapping_analysis,
            "counts": {
                "total_raw_rows": len(data_rows),
                "extracted_measures": len(extracted_items),
                "auto_activated_rules": len(extracted_items),
                "skipped_rows": skipped_rows,
            },
        }

    @classmethod
    def _parse_docx(cls, file_path: Path, file_name: str, file_id: str) -> dict[str, Any]:
        """解析 docx：按段落抽取正文，再交给非结构化条款切分逻辑。"""
        # 延迟导入可选依赖，未安装 python-docx 时不影响其他格式的解析。
        import docx

        doc = docx.Document(str(file_path))
        # 逐段清洗并丢弃空段，保留原始段落顺序用于条款切分。
        paragraphs = [sanitize_untrusted_text(p.text) for p in doc.paragraphs if sanitize_untrusted_text(p.text)]
        full_text = "\n".join(paragraphs)
        return cls._parse_unstructured_blocks(
            full_text=full_text,
            file_name=file_name,
            file_id=file_id,
            extraction_method="DOCX_LAYOUT_PARSER",
        )

    @classmethod
    def _parse_pdf(cls, file_path: Path, file_name: str, file_id: str) -> dict[str, Any]:
        """解析 PDF：逐页提取文本层并标注页码，再按条款切分。"""
        # 延迟导入 pypdf，避免未安装该依赖时影响服务启动。
        from pypdf import PdfReader

        reader = PdfReader(str(file_path))
        pages_text = []
        # 逐页提取文本并标注页码，便于回溯条款所在页。
        for idx, page in enumerate(reader.pages):
            t = sanitize_untrusted_text(page.extract_text() or "")
            if t:
                pages_text.append(f"[第{idx + 1}页] {t}")
        full_text = "\n".join(pages_text)
        return cls._parse_unstructured_blocks(
            full_text=full_text,
            file_name=file_name,
            file_id=file_id,
            extraction_method="PDF_TEXT_LAYER",
        )

    @classmethod
    def _parse_text(cls, file_path: Path, file_name: str, file_id: str) -> dict[str, Any]:
        """解析纯文本/markdown 文件：整体清洗后按条款切分。"""
        # 纯文本统一按 UTF-8 解码，非法字节用替换符处理，避免解析中断。
        raw = file_path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        return cls._parse_unstructured_blocks(
            full_text=sanitize_untrusted_text(text),
            file_name=file_name,
            file_id=file_id,
            extraction_method="TEXT_SECTION_PARSER",
        )

    @classmethod
    def _parse_unstructured_blocks(
        cls,
        *,
        full_text: str,
        file_name: str,
        file_id: str,
        extraction_method: str,
    ) -> dict[str, Any]:
        """把非结构化正文按空行切块、按条款标题切分，并为每段补默认业务字段。"""
        # 按空行切块并过滤过短片段，减少目录、页眉等噪声；整篇无空行时退化为单块。
        blocks = [b.strip() for b in re.split(r"\n{2,}", full_text) if len(b.strip()) >= 15]
        # 全文没有空行分段时，把整篇正文当作一个块，避免丢失内容。
        if not blocks and full_text.strip():
            blocks = [full_text.strip()]

        # Split only explicit numbered measure headings, leaving subordinate
        # requirements and exceptions in the same source clause.
        measure_heading = re.compile(
            r"(?m)^(?=[（(]\s*\d+\s*[）)]\s*[^：:\n]{2,40}(?:政策|补助|补贴|措施)[：:])"
        )
        clauses = [part.strip() for block in blocks for part in measure_heading.split(block) if part.strip()]
        items: list[dict[str, Any]] = []
        # 每个条款块生成一条措施；标题取首行冒号前的部分，用于兜底命名。
        for idx, blk in enumerate(clauses, 1):
            first_line = blk.split("\n")[0]
            # 标题截断到60字，避免个别无标点长句把整段正文当成标题。
            title = re.split(r"[：:]", first_line, maxsplit=1)[0][:60]
            business_data = {
                "year": "2026",
                "issue_region": "江西省",
                "applicable_region": "江西省全省",
                "policy_name": title or f"{Path(file_name).stem}-条款{idx}",
                "doc_title_and_no": file_name,
                "category_1": cls._guess_category(blk),
                # 命中困难群体关键词视为“倾斜”政策，否则按普惠处理，作为缺省属性。
                "policy_attribute": "倾斜" if any(k in blk for k in ("低保", "特困", "脱贫", "防止返贫")) else "普惠",
                "target_group": "符合条件的防止返贫致贫对象或相关农户",
                "policy_content": blk,
                "eligibility_condition": blk,
            }
            raw_all = {"段落序号": idx, "原始条款正文": blk, "来源文件名": file_name}
            item = cls._assemble_measure_item(
                file_id=file_id,
                file_name=file_name,
                sheet_name="正文条款",
                row_number=idx,
                total_columns=3,
                business_data=business_data,
                raw_all_fields=raw_all,
                ignored_headers=[],
                extraction_method=extraction_method,
            )
            if item:
                # 非结构化文档缺少原表字段佐证，强制标记需人工复核。
                item["rule"]["source_review_required"] = True
                items.append(item)

        return {
            "items": items,
            "field_mapping_report": {
                "total_columns": 7,
                "recognized_business_count": 7,
                "ignored_non_business_count": 0,
                "business_columns": [
                    {"raw_header": "章节标题", "canonical_key": "policy_name", "label": "政策名称"},
                    {"raw_header": "正文内容", "canonical_key": "policy_content", "label": "政策内容"},
                    {"raw_header": "适用条件提取", "canonical_key": "eligibility_condition", "label": "政策适用条件"},
                ],
                "ignored_columns": [],
                "template_type": f"非结构化文档语义分块解析（{extraction_method}）",
            },
            "counts": {
                "total_raw_rows": len(clauses),
                "extracted_measures": len(items),
                "auto_activated_rules": 0,
                "skipped_rows": 0,
            },
        }

    @classmethod
    def _guess_category(cls, text: str) -> str:
        """按关键词把条款正文粗分类到 15 类；无法判断时返回空串（不兜底为综合保障）。

        顺序即优先级：越靠前越具体，避免"救助"这类宽词把医疗救助误判成社会帮扶。
        """
        mapping = [
            # 先判专有名词，避免被宽词抢走
            (["公益性岗位", "公益岗", "护林员", "保洁员", "光伏公益"], "公益岗位帮扶"),
            (["雨露计划", "助学贷款", "助学金", "学前教育资助", "普通高中资助", "中职免学费"], "其他教育帮扶"),
            (["义务教育", "寄宿生补助", "非寄宿生补助", "免学杂费", "营养改善"], "义务教育保障"),
            # 受灾/因灾字样优先于住房重建措辞：如"受灾群众住房倒塌恢复重建补助"应归因灾救助
            (["因灾", "救灾", "受灾", "冬春救助", "倒塌损坏", "倒塌恢复"], "因灾救助"),
            (["危房改造", "住房安全", "房屋修缮", "重建补助"], "住房安全保障"),
            (["饮水安全", "自来水", "供水", "水井", "水质"], "饮水安全保障"),
            (["临时救助", "遇困即扶", "孤儿补助", "慈善救助"], "社会帮扶"),
            (["厕所改造", "农机购置", "动力电", "无障碍改造"], "生产生活条件改善"),
            (["易地搬迁", "易地扶贫搬迁", "扶贫搬迁", "搬迁安置", "水库移民"], "搬迁"),
            # 道路硬化/入户道路归基础设施，先于生产生活条件改善的宽泛匹配
            (["基础设施", "道路硬化", "入户道路", "通电", "通网"], "基础设施建设"),
            (["小额信贷", "贴息", "防贫保险", "创业担保贷款"], "金融帮扶"),
            (["技能培训", "职业培训", "交通补贴", "创业补贴", "求职补贴", "就业奖补"], "就业帮扶"),
            (["种植", "养殖", "产业奖补", "以奖代补", "林果", "油茶", "稻谷"], "产业帮扶"),
            (["医疗救助", "大病保险", "基本医保", "倾斜救助", "资助参保", "慢病"], "健康帮扶"),
            (["低保", "特困", "残疾", "高龄", "养老", "五保", "兜底"], "综合保障"),
        ]
        for keywords, category in mapping:
            if any(k in text for k in keywords):
                return category
        return ""

    @classmethod
    def _assemble_measure_item(
        cls,
        *,
        file_id: str,
        file_name: str,
        sheet_name: str,
        row_number: int,
        total_columns: int,
        business_data: dict[str, Any],
        raw_all_fields: dict[str, Any],
        ignored_headers: list[str],
        extraction_method: str,
    ) -> Optional[dict[str, Any]]:
        """把一行业务字段组装成措施、文档、版本、来源、规则与向量块六部分结构。"""
        policy_name = (
            business_data.get("policy_name")
            or business_data.get("category_3")
            or business_data.get("category_2")
            or business_data.get("doc_title_and_no")
        )
        # 连政策名称都取不到时无法建措施，返回 None 由调用方计入跳过行。
        if not policy_name:
            return None
        # 清洗源表单元格中残留的换行符，避免政策名称在推荐表与归因中异常断行
        policy_name = re.sub(r"[\r\n]+", "", str(policy_name)).strip()
        if not policy_name:
            return None

        # 优先使用原表分类，但必须归一化到 15 类白名单；无法归一才走关键词推断
        from app.domain.matching.policy_categories import extract_policy_category_path, normalize_category

        cat_1 = (
            normalize_category(business_data.get("category_1"))
            or cls._guess_category(f"{policy_name} {business_data.get('policy_content', '')}")
        )
        raw_cat_2 = business_data.get("category_2")
        raw_cat_3 = business_data.get("category_3")
        raw_cat_4 = business_data.get("category_4")
        raw_cat_5 = business_data.get("category_5")
        cat_2 = re.sub(r"[\r\n]+", "", str(raw_cat_2)).strip() if raw_cat_2 else None
        cat_3 = re.sub(r"[\r\n]+", "", str(raw_cat_3)).strip() if raw_cat_3 else None
        cat_4 = re.sub(r"[\r\n]+", "", str(raw_cat_4)).strip() if raw_cat_4 else None
        cat_5 = re.sub(r"[\r\n]+", "", str(raw_cat_5)).strip() if raw_cat_5 else None
        category_path = extract_policy_category_path(
            category_1=cat_1,
            category_2=cat_2,
            category_3=cat_3,
            extra_levels=[cat_4, cat_5],
        )

        # 政策属性优先采用原表值，缺失时再按适用对象是否含困难群体推断。
        raw_attr = str(business_data.get("policy_attribute") or "")
        if "倾斜" in raw_attr:
            attr = "倾斜"
        elif "普惠" in raw_attr:
            attr = "普惠"
        else:
            target_txt = str(business_data.get("target_group") or "")
            attr = "倾斜" if any(k in target_txt for k in ("防止返贫", "脱贫", "低保", "特困", "重度残疾")) else "普惠"

        region_text = (
            business_data.get("applicable_region")
            or business_data.get("issue_region")
            or "江西省全省"
        )
        # 适用范围可能用逗号、顿号、分号或空格分隔，统一切成地区列表。
        applicable_regions = [
            r.strip() for r in re.split(r"[,，、;；\s]+", region_text) if r.strip()
        ]

        source_ref_id = f"SRC_{uuid.uuid4().hex[:10].upper()}"
        natural_summary = SmartFieldRecognizer.build_natural_row_summary(
            file_name=file_name,
            sheet_name=sheet_name,
            row_number=row_number,
            total_columns=total_columns,
            business_data=business_data,
            raw_all_fields=raw_all_fields,
            ignored_headers=ignored_headers,
        )

        # 业务字段只保留识别成功的列，原始全量列另行存入溯源字段。
        # 将识别出的业务字段转为带中文标签的字典供详情面板清晰展示
        labeled_business_fields: dict[str, Any] = {}
        for k, v in business_data.items():
            label = CANONICAL_BUSINESS_REGISTRY.get(k, {}).get("label", k)
            labeled_business_fields[label] = v

        rule_dsl = AutoRuleBuilder.build_rule_dsl(
            business_data=business_data,
            source_ref_id=source_ref_id,
        )

        workflow_spec = {
            "application_workflow": business_data.get("application_workflow") or "按当地乡镇/经办部门窗口或线上平台申报核验",
            "implement_department": business_data.get("implement_department")
            or business_data.get("issuer_department")
            or "当地相关行业主管部门",
            "contact_org_person": business_data.get("contact_org_person") or "详询乡镇便民服务中心或县级主管部门",
            "contact_phone": business_data.get("contact_phone") or "以当地公示电话为准",
        }

        dimension_tags = {
            "labor_capacity_type": business_data.get("labor_capacity_type") or "无限制",
            "health_status": business_data.get("health_status") or "无限制",
            "labor_age_range": business_data.get("labor_age_range") or "无限制",
            "poverty_cause_type": business_data.get("poverty_cause_type") or "无限制",
            "category_path": category_path,
        }
        if cat_4:
            dimension_tags["category_4"] = cat_4
        if cat_5:
            dimension_tags["category_5"] = cat_5

        # 拼装检索块文本：地区、政策名称、多级分类路径、原文片段与补贴标准共同构成检索语料。
        fragments = source_fragments(
            business_data.get("target_group") or "",
            business_data.get("eligibility_condition") or "",
            business_data.get("policy_content") or "",
        )
        cat_path_str = " ".join(category_path)
        chunk_text = (
            f"【{region_text}】{policy_name}（{cat_path_str}）"
            + " ".join(f"【{'／'.join(fragment['sources'])}】{fragment['text']}" for fragment in fragments)
            + f" 补贴标准：{rule_dsl['amount']['display_text']}"
            f" 维度要求：{dimension_tags['health_status']} {dimension_tags['poverty_cause_type']} {dimension_tags['labor_capacity_type']}"
        )
        # 关键词去重后排序，保证同一文本生成的索引串稳定可复现。
        keywords = " ".join(sorted(set(fast_chinese_tokens(chunk_text))))
        embedding_vec = compute_local_feature_vector(chunk_text)

        # 返回结构化结果，金额计算模式为 UNSPECIFIED 时视为服务类措施而非资金补贴。
        return {
            "measure": {
                "canonical_name": policy_name,
                "category_1": cat_1,
                "category_2": cat_2,
                "category_3": cat_3,
                "measure_kind": "MEASURE" if rule_dsl["amount"]["calc_mode"] != "UNSPECIFIED" else "SERVICE",
                "policy_attribute": attr,
            },
            "document": {
                "title": business_data.get("doc_title_and_no") or file_name,
                "doc_no": business_data.get("doc_title_and_no") or None,
                "issuer": business_data.get("issuer_department") or business_data.get("implement_department"),
                "issue_region": business_data.get("issue_region") or region_text,
                "issued_on": business_data.get("year") or "2026",
            },
            "version": {
                "applicable_regions": applicable_regions,
                "region_text": region_text,
                "year": business_data.get("year") or "2026",
                "valid_from": business_data.get("valid_from"),
                "valid_to": business_data.get("valid_to"),
                "target_groups_text": business_data.get("target_group") or "符合条件的防止返贫致贫对象及相关农户",
                "conditions_text": business_data.get("eligibility_condition") or "详见政策内容与主管部门核验条件",
                "content_text": business_data.get("policy_content") or policy_name,
                "support_method": business_data.get("support_method"),
                "benefit_category": business_data.get("benefit_category"),
                "amount_spec": rule_dsl["amount"],
                "workflow_spec": workflow_spec,
                "dimension_tags": dimension_tags,
                "keyword_terms": keywords,
            },
            "source_ref": {
                "source_ref_id": source_ref_id,
                "locator_json": {
                    "file_name": file_name,
                    "sheet": sheet_name,
                    "row_number": row_number,
                    "total_columns": total_columns,
                    "recognized_business_columns": len(business_data),
                    "external_attachment_ref": raw_all_fields.get("【补充】数据来源文件")
                    or raw_all_fields.get("【补充】来源URL/出处"),
                },
                "natural_summary": natural_summary,
                "business_fields_json": labeled_business_fields,
                "raw_all_fields_json": raw_all_fields,
                "ignored_fields_json": ignored_headers,
                "extraction_method": extraction_method,
            },
            "rule": rule_dsl,
            "chunk": {
                "content": chunk_text,
                "keyword_terms": keywords,
                "embedding_json": embedding_vec,
            },
        }
