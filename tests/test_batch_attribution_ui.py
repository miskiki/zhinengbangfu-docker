"""批量结果归因与覆盖缺口展示的静态回归测试。"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")


def test_map_batch_result_passes_attribution():
    """mapBatchResultToGroup 必须透传 attribution 与 coverage_gaps。"""
    assert "attribution: res.attribution" in APP
    assert "coverage_gaps: res.coverage_gaps" in APP


def test_batch_card_renders_attribution():
    """批量结果卡片必须以简洁纯文本 answer-lead 渲染归因文字。"""
    assert 'v-if="res.attribution"' in APP
    assert "answer-lead" in APP


def test_table_component_has_coverage_gap_block():
    """推荐表组件必须渲染覆盖缺口提示，且空表分支不得引用未定义的 fg 变量。"""
    table = (ROOT / "frontend" / "src" / "components" / "FamilyRecommendationsTable.vue").read_text(encoding="utf-8")
    assert "coverage-gaps" in table or "coverageGaps" in table
    assert "coverage-gap-box" in table
    # 空表（invalidResultCode）分支位于 v-for 之外，不能访问 fg.coverage_gaps
    invalid_section = table.split("v-else-if=\"familyGroups")[0]
    assert "fg.coverage_gaps" not in invalid_section

    css = (ROOT / "frontend" / "src" / "styles" / "v4.css").read_text(encoding="utf-8")
    assert ".coverage-gap-box" in css
