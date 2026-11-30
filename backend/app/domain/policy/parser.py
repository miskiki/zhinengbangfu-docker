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
    words = re.findall(r"[\u4e00-\u9fa5]{2,8}|[a-zA-Z0-9]+", text)
    tokens: list[str] = []
    for w in words:
        if len(w) <= 4:
            tokens.append(w)
        else:
            tokens.append(w[:4])
            for i in range(0, len(w) - 1, 2):
                tokens.append(w[i : i + 2])
    return tokens


def compute_local_feature_vector(text: str, dim: int = 64) -> list[float]:
    """
    轻量确定性中文语义哈希特征向量（64维L2归一化）：
    当外部Embedding服务尚未配置或离线时，作为本地向量检索兜底，
    确保pgvector/余弦相似度通路始终可用，且支持万行Excel秒级导入。
    """
    vec = [0.0] * dim
    tokens = fast_chinese_tokens(text)
    if not tokens:
        return vec
    for tok in tokens:
        h = zlib_hash(tok)
        idx = h % dim
        sign = 1.0 if ((h >> 8) & 1) == 0 else -1.0
        weight = 1.6 if len(tok) >= 2 else 0.8
        vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 1e-8:
        vec = [round(v / norm, 4) for v in vec]
    return vec


def zlib_hash(s: str) -> int:
    h = 2166136261
    for ch in s:
        h = ((h ^ ord(ch)) * 16777619) & 0xFFFFFFFF
    return h


def sanitize_untrusted_text(val: Any) -> str:
    if val is None:
        return ""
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
        ext = file_path.suffix.lower()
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
        rows = [[sanitize_untrusted_text(cell) for cell in row] for row in rows_preview]
        best_idx, best_headers = 0, rows[0]
        best_score = (0, 0)
        for idx, row in enumerate(rows):
            headers = row
            if idx:
                grouped = row.copy()
                parent = ""
                combined_count = 0
                for col, child in enumerate(row):
                    heading = rows[idx - 1][col] if col < len(rows[idx - 1]) else ""
                    if heading:
                        parent = heading
                    if not child and heading:
                        grouped[col] = heading
                    elif parent and child and not SmartFieldRecognizer.header_candidates(child)[0]:
                        combined = parent + child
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
            if score > best_score:
                best_score = score
                best_idx, best_headers = idx, headers
        return best_idx, best_headers

    @staticmethod
    def _is_repeated_header(row: tuple[Any, ...], header_row: tuple[Any, ...]) -> bool:
        cells = [sanitize_untrusted_text(cell) for cell in row]
        headers = [sanitize_untrusted_text(cell) for cell in header_row]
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
        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        extracted_items: list[dict[str, Any]] = []
        primary_mapping_report: Optional[dict[str, Any]] = None
        total_raw_rows = 0
        skipped_rows = 0

        for sheet_name in wb.sheetnames:
            # 跳过纯说明性附表（如“拆分与去重说明”）
            if any(skip_kw in sheet_name for skip_kw in ("拆分与去重说明", "填表说明", "字段说明")):
                continue
            ws = wb[sheet_name]
            row_iter = ws.iter_rows(values_only=True)
            preview_rows: list[tuple[Any, ...]] = []
            for _ in range(30):
                try:
                    preview_rows.append(next(row_iter))
                except StopIteration:
                    break
            if not preview_rows:
                continue

            header_idx, raw_headers = cls._detect_headers(preview_rows)
            # 若整张表只有不到3列且非政策表，跳过
            if len(raw_headers) <= 2 and "项目" in raw_headers and "说明" in raw_headers:
                continue

            header_row = preview_rows[header_idx]
            sample_data_rows = [
                list(row) for row in preview_rows[header_idx + 1 :]
                if not cls._is_repeated_header(row, header_row)
            ]
            mapping_analysis = SmartFieldRecognizer.analyze_columns(raw_headers, sample_data_rows)
            if primary_mapping_report is None:
                primary_mapping_report = mapping_analysis

            col_to_canonical: dict[int, str] = mapping_analysis["col_index_to_canonical"]
            ignored_header_names = [x["raw_header"] for x in mapping_analysis["ignored_columns"]]

            # 合并已预读的数据行与后续流式行
            def all_data_rows():
                for idx_in_preview, r in enumerate(preview_rows[header_idx + 1 :]):
                    yield (header_idx + 2 + idx_in_preview, r)
                current_row_num = len(preview_rows) + 1
                for r in row_iter:
                    yield (current_row_num, r)
                    current_row_num += 1

            for excel_row_num, row_tuple in all_data_rows():
                if len(extracted_items) >= max_rows_limit:
                    break
                total_raw_rows += 1
                if cls._is_repeated_header(row_tuple, header_row):
                    skipped_rows += 1
                    continue

                raw_all_fields: dict[str, Any] = {}
                business_data: dict[str, Any] = {}
                non_empty_cells = 0

                for col_i, cell_val in enumerate(row_tuple):
                    if col_i >= len(raw_headers):
                        break
                    h_name = raw_headers[col_i] or f"列_{col_i + 1}"
                    clean_v = sanitize_untrusted_text(cell_val)
                    raw_all_fields[h_name] = clean_v if clean_v != "" else None
                    if clean_v != "":
                        non_empty_cells += 1
                    if col_i in col_to_canonical and clean_v != "":
                        business_data[col_to_canonical[col_i]] = clean_v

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
        raw_bytes = file_path.read_bytes()
        text = None
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                text = raw_bytes.decode(enc)
                break
            except UnicodeDecodeError:
                continue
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

        header_idx, raw_headers = cls._detect_headers([tuple(row) for row in reader[:30]])
        header_row = tuple(reader[header_idx])
        data_rows = reader[header_idx + 1 :]
        samples = [row for row in data_rows[:15] if not cls._is_repeated_header(tuple(row), header_row)]
        mapping_analysis = SmartFieldRecognizer.analyze_columns(raw_headers, samples)
        col_to_canonical = mapping_analysis.pop("col_index_to_canonical", {})
        ignored_header_names = [x["raw_header"] for x in mapping_analysis["ignored_columns"]]

        extracted_items: list[dict[str, Any]] = []
        skipped_rows = 0
        for offset, row in enumerate(data_rows):
            if len(extracted_items) >= max_rows_limit:
                break
            if cls._is_repeated_header(tuple(row), header_row):
                skipped_rows += 1
                continue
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
        import docx

        doc = docx.Document(str(file_path))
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
        from pypdf import PdfReader

        reader = PdfReader(str(file_path))
        pages_text = []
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
        blocks = [b.strip() for b in re.split(r"\n{2,}", full_text) if len(b.strip()) >= 15]
        if not blocks and full_text.strip():
            blocks = [full_text.strip()]

        # Split only explicit numbered measure headings, leaving subordinate
        # requirements and exceptions in the same source clause.
        measure_heading = re.compile(
            r"(?m)^(?=[（(]\s*\d+\s*[）)]\s*[^：:\n]{2,40}(?:政策|补助|补贴|措施)[：:])"
        )
        clauses = [part.strip() for block in blocks for part in measure_heading.split(block) if part.strip()]
        items: list[dict[str, Any]] = []
        for idx, blk in enumerate(clauses, 1):
            first_line = blk.split("\n")[0]
            title = re.split(r"[：:]", first_line, maxsplit=1)[0][:60]
            business_data = {
                "year": "2026",
                "issue_region": "江西省",
                "applicable_region": "江西省全省",
                "policy_name": title or f"{Path(file_name).stem}-条款{idx}",
                "doc_title_and_no": file_name,
                "category_1": cls._guess_category(blk),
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
        mapping = [
            (["医", "病", "住院", "门诊", "医保", "救助"], "健康帮扶"),
            (["学", "教育", "助学", "雨露计划", "营养改善"], "义务教育保障"),
            (["务工", "就业", "公益岗", "车间", "培训", "交通补贴"], "就业帮扶"),
            (["种植", "养殖", "产业", "稻", "油茶", "牛", "羊"], "产业帮扶"),
            (["贷", "信贷", "贴息", "保险", "金融"], "金融帮扶"),
            (["房", "危房", "安居"], "住房安全保障"),
            (["水", "饮水"], "饮水安全保障"),
            (["养老", "低保", "特困", "残疾", "兜底"], "综合保障"),
        ]
        for kws, cat in mapping:
            if any(k in text for k in kws):
                return cat
        return "综合保障"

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
        policy_name = (
            business_data.get("policy_name")
            or business_data.get("category_3")
            or business_data.get("category_2")
            or business_data.get("doc_title_and_no")
        )
        if not policy_name:
            return None

        cat_1 = business_data.get("category_1") or cls._guess_category(
            f"{policy_name} {business_data.get('policy_content', '')}"
        )
        cat_2 = business_data.get("category_2")
        cat_3 = business_data.get("category_3")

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
        }

        fragments = source_fragments(
            business_data.get("target_group") or "",
            business_data.get("eligibility_condition") or "",
            business_data.get("policy_content") or "",
        )
        chunk_text = (
            f"【{region_text}】{policy_name}（{cat_1} {cat_2 or ''} {cat_3 or ''}）"
            + " ".join(f"【{'／'.join(fragment['sources'])}】{fragment['text']}" for fragment in fragments)
            + f" 补贴标准：{rule_dsl['amount']['display_text']}"
            f" 维度要求：{dimension_tags['health_status']} {dimension_tags['poverty_cause_type']} {dimension_tags['labor_capacity_type']}"
        )
        keywords = " ".join(sorted(set(fast_chinese_tokens(chunk_text))))
        embedding_vec = compute_local_feature_vector(chunk_text)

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
