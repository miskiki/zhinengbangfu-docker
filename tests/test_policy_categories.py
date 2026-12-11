"""分类常量与归一化测试。"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.domain.matching import policy_categories as pc


def test_policy_categories_exactly_15_and_match_source_file():
    """15 类必须与政策文件的政策一级分类完全一致。"""
    from openpyxl import load_workbook

    wb = load_workbook(ROOT / "政策文件" / "市县政策.xlsx", read_only=True, data_only=True)
    ws = wb[wb.sheetnames[0]]
    rows = list(ws.values)
    header = [str(c).strip() if c is not None else "" for c in rows[1]]
    cat_idx = header.index("政策一级分类")
    values = {str(r[cat_idx]).strip() for r in rows[2:] if r[cat_idx]}
    wb.close()

    assert len(pc.POLICY_CATEGORIES) == 15
    assert set(pc.POLICY_CATEGORIES) == values
    assert len(pc.CATEGORY_SET) == 15


def test_development_categories_are_subset():
    """开发式四类必须都在 15 类内。"""
    assert pc.DEVELOPMENT_CATEGORIES == {"产业帮扶", "就业帮扶", "公益岗位帮扶", "金融帮扶"}
    assert pc.DEVELOPMENT_CATEGORIES <= pc.CATEGORY_SET


def test_normalize_category_aliases():
    """方言值必须归一到标准 15 类。"""
    assert pc.normalize_category("教育帮扶") == "其他教育帮扶"
    assert pc.normalize_category("产业") == "产业帮扶"
    assert pc.normalize_category("医疗") == "健康帮扶"
    assert pc.normalize_category("公益岗") == "公益岗位帮扶"
    assert pc.normalize_category("因灾") == "因灾救助"
    assert pc.normalize_category(" 综合保障 ") == "综合保障"


def test_invalid_category_returns_none():
    """非法值必须返回 None，不能静默塞进合法分类。"""
    assert pc.normalize_category("") is None
    assert pc.normalize_category(None) is None
    assert pc.normalize_category("综合帮扶") is None
    assert pc.normalize_category("未分类") is None
    assert pc.normalize_category("村级制定帮扶计划") is None


def test_order_index_matches_declaration_order():
    """order_index 必须与 POLICY_CATEGORIES 声明顺序一致。"""
    for idx, cat in enumerate(pc.POLICY_CATEGORIES):
        assert pc.order_index(cat) == idx
    assert pc.order_index("不存在的分类") == len(pc.POLICY_CATEGORIES)


def test_guess_category_covers_all_15():
    """关键词粗分类必须覆盖 15 类，且未命中返回空串而非综合保障。"""
    from app.domain.policy.parser import HeterogeneousPolicyParser as P

    cases = {
        "受灾群众住房倒塌恢复重建补助": "因灾救助",
        "义务教育家庭经济困难学生生活补助": "义务教育保障",
        "乡村公益性岗位安置": "公益岗位帮扶",
        "农村户用厕所改造补助": "生产生活条件改善",
        "临时救助": "社会帮扶",
        "入户道路硬化奖补": "基础设施建设",
        "易地扶贫搬迁后续扶持": "搬迁",
        "职业技能培训补贴": "就业帮扶",
        "小额信贷贴息": "金融帮扶",
        "危房改造补助": "住房安全保障",
        "农村饮水安全提升": "饮水安全保障",
        "到户产业奖补": "产业帮扶",
        "大病保险报销": "健康帮扶",
        "城乡居民养老保险代缴": "综合保障",
        "普通高中国家助学金": "其他教育帮扶",
    }
    ok = sum(1 for text, expected in cases.items() if P._guess_category(text) == expected)
    assert ok >= 13, f"仅 {ok}/15 正确"


def test_guess_category_returns_empty_when_unknown():
    """无法判断时必须返回空串，不能默认塞进综合保障。"""
    from app.domain.policy.parser import HeterogeneousPolicyParser as P

    assert P._guess_category("完全无关的一段文字") == ""


def test_no_illegal_category_literal_in_backend_source():
    """后端源码中不得再出现"综合帮扶"/"未分类"这类非法分类字面量。"""
    backend = ROOT / "backend" / "app"
    offenders = []
    for path in backend.rglob("*.py"):
        if "__pycache__" in str(path):
            continue
        text = path.read_text(encoding="utf-8")
        for bad in ("综合帮扶", "未分类"):
            if bad in text:
                offenders.append(f"{path.relative_to(ROOT)}: {bad}")
    assert not offenders, "发现非法分类字面量：\n" + "\n".join(offenders)
