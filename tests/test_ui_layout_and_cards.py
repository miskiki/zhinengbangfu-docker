"""前端布局回归测试。

1. 「开启新推荐 / 开启新对话」为侧栏最上方的主操作；
2. 智能对话中智能体回答下方的「引用的数据库政策卡片」已完全移除。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = (ROOT / "frontend" / "src" / "App.vue").read_text(encoding="utf-8")
CSS = (ROOT / "frontend" / "src" / "styles" / "v4.css").read_text(encoding="utf-8")
CLIENT = (ROOT / "frontend" / "src" / "api" / "client.ts").read_text(encoding="utf-8")


def test_new_conversation_button_is_topmost_action():
    assert APP.count('class="rail-new"') == 1
    btn = APP.index('class="rail-new"')
    assert btn < APP.index("工作空间"), "新建按钮应位于「工作空间」导航之前"
    assert btn < APP.index("最近会话"), "新建按钮应位于「最近会话」之前"
    assert 'id="i-plus"' in APP  # 按钮图标仍存在


def test_sidebar_bottom_is_compact_settings_trigger():
    """底部署名压缩为可点击的设置入口：策字 + 系统名垂直居中。"""
    assert 'class="demo-indicator"' not in APP  # Reranker 状态行已删除
    assert "RRF融合精排兜底就绪" not in APP
    assert "在线精排就绪" not in APP
    assert 'class="profile-dot"' in APP and "@click" in APP
    # 点击「策」触发弹窗（@click 在 profile 容器上）
    assert '@click="openSettings"' in APP
    assert 'class="profile"' in APP and 'class="profile-dot"' in APP
    # 署名只保留系统名，副标题"智能帮扶工作台"从底部移除
    bottom = APP[APP.index("rail-bottom"):APP.index("rail-bottom") + 500]
    assert "江西省智能帮扶系统" in bottom


def test_settings_modal_is_settings_center_with_model_section():
    """设置弹窗采用设置中心布局：左侧分类导航（目前仅模型设置），右侧内容。"""
    assert 'class="settings-modal-mask"' in APP
    assert 'class="settings-center"' in APP or 'class="settings-shell"' in APP
    assert "settingsModalOpen" in APP
    assert "currentPage === 'settings'" not in APP  # 不再有独立设置页
    assert "偏好设置" not in APP  # 侧栏偏好设置入口已移除
    # 原设置页的四个模型子标签仍在（在弹窗右侧内容里）
    for tab in ("对话模型", "嵌入模型", "重排模型", "上下文"):
        assert tab in APP
    # 弹窗标题改为"设置"，内部导航含"模型设置"
    assert 'class="settings-center-title"' in APP
    # 左侧设置分类导航（区别于内部模型子标签）
    assert 'class="settings-catalog"' in APP
    assert 'settings-catalog-item' in APP
    # 右上角关闭按钮
    assert 'class="settings-close"' in APP
    # 过渡动画 + 遮罩模糊（参考智枢风格）
    assert "settings-modal-mask" in CSS and "backdrop-filter" in CSS
    assert ".settings-modal-enter" in CSS or "settings-fade" in CSS


def test_recent_sessions_has_more_space():
    """最近会话区域占据侧栏剩余空间（flex 放大 + 可滚动）。"""
    assert ".recent-list" in CSS
    recent_css = CSS[CSS.index(".recent-list"):CSS.index(".recent-list") + 160]
    assert "flex: 1" in recent_css or "flex-grow: 1" in recent_css
    assert "overflow-y: auto" in recent_css


def test_agent_cited_policy_card_is_removed():
    assert "引用的数据库政策卡片" not in APP
    assert "cited-policies-box" not in APP
    assert "cited-policy-grid" not in APP
    assert "cited-policy-item" not in APP
    assert "cited_policies" not in APP  # 流式初始化 payload 中也不再残留
    assert ".cited-policies-box" not in CSS
    assert ".cited-policy-item" not in CSS


def test_agent_answer_body_and_family_table_remain():
    assert "agent-answer-text md-body" in APP
    assert "<FamilyRecommendationsTable" in APP


def test_page_intro_and_session_id_hidden():
    # 两个页面标题下的介绍文字已删除
    assert "可直接查询库内全部" not in APP
    assert "输入一户或多户家庭情况，自动拆户匹配" not in APP
    # 会话 / 对话 ID 不再展示在界面（变量名保留在脚本中属后台逻辑）
    assert "推荐会话 ID:" not in APP
    assert "对话 ID:" not in APP
    assert 'class="thread-date"' not in APP


def test_context_bar_replaced_by_donut():
    # 原文字说明与横向长条已移除
    assert "上下文剩余约" not in APP
    assert "上下文记忆剩余约" not in APP
    assert 'class="token-row"' not in APP
    assert 'class="meter"' not in APP
    # 多色环形占比图（输入框右上角），两页各一个
    assert APP.count('class="context-donut"') == 2
    assert "const donutGradient = computed" in APP
    assert "conic-gradient(" in APP
    assert ".context-donut" in CSS and ".donut-hole" in CSS
    # 点击弹出明细弹窗仍保留，但已精简：移除横向长条与冗长的淘汰策略文字
    assert APP.count('class="context-pop"') == 2
    assert "pop-meter" not in APP and ".pop-meter" not in CSS
    assert "物理淘汰策略" not in APP
    assert "上下文占用 {{ tokenPercent }}%" in APP


def test_topbar_status_and_settings_button_removed():
    # 右上角：政策库统计、Reranker 状态、模型配置按钮整块移除
    assert 'class="top-actions"' not in APP
    assert "条措施" not in APP
    assert "份原文件" not in APP
    assert "Reranker 离线保障模式" not in APP
    assert 'title="模型与上下文设置"' not in APP
    assert ".top-actions" not in CSS and ".env-badge" not in CSS
    assert ".connected" not in CSS and ".top-tool" not in CSS
    # 设置入口改为点击左下角「策」字弹窗，不再有侧栏导航入口
    assert "switchPage('settings')" not in APP


def test_workspace_sample_section_removed_and_max_rows_fixed():
    # 文件导入页的参考样本快捷导入整块已删除
    assert "检测到项目工作区" not in APP
    assert "参考样本" not in APP
    assert "单次最大解析行数" not in APP
    assert "极速体验" not in APP
    assert "workspaceSampleFiles" not in APP
    assert "handleImportWorkspaceSample" not in APP
    assert "getWorkspaceSampleFiles" not in APP and "getWorkspaceSampleFiles" not in CLIENT
    assert "importWorkspaceSample" not in APP and "importWorkspaceSample" not in CLIENT
    # 解析行数固定为最大值，无下拉调节
    assert "const importMaxRows = 10000" in APP
    assert "uploadPolicyFiles(files, importMaxRows)" in APP
    assert "importMaxRows.value" not in APP


def test_survey_badges_and_deduplicated_policy_drawer():
    table_vue = (ROOT / "frontend" / "src" / "components" / "FamilyRecommendationsTable.vue").read_text(encoding="utf-8")
    assert "pill compact-tag survey-boost" in table_vue
    assert "发展意愿增补" in table_vue
    assert "survey-tag-inline" in table_vue
    assert "survey-row-boost" not in table_vue
    assert ".pill.survey-boost" in CSS
    assert ".pill.compact-tag" in CSS
    assert "survey-row-boost" not in CSS
    assert "formatDimensionConstraints" in APP
    assert "nonEmptyRawFields" in APP
    assert "source_preview?.natural_summary" not in APP
    assert "标准：${amt}" not in table_vue

