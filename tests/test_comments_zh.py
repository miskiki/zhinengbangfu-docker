"""中文注释规范回归测试。

背景：为提升代码可维护性与稳定性，项目要求后端源码的模块、类、函数一律使用中文 docstring，
关键逻辑处的中文行内注释不得被后续重构悄悄删掉。

本测试只做静态扫描，不导入业务模块，确保即使依赖缺失也能稳定执行。
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN_DIRS = (ROOT / "backend" / "app", ROOT / "backend" / "scripts")
CJK_RANGE = ("\u4e00", "\u9fff")
DOC_NODE_TYPES = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)


def _has_chinese(text: str) -> bool:
    """判断文本中是否包含中文字符。"""
    return any(CJK_RANGE[0] <= char <= CJK_RANGE[1] for char in (text or ""))


def _iter_python_files():
    """遍历待检查的 Python 源文件，跳过缓存目录。"""
    for base in SCAN_DIRS:
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            yield path


def _node_label(node) -> str:
    """生成便于定位的节点名称（模块用 <module>，其余用定义名）。"""
    return "<module>" if isinstance(node, ast.Module) else getattr(node, "name", "<unknown>")


def test_every_module_class_and_function_has_chinese_docstring():
    """模块、类与函数（含嵌套函数）都必须有中文 docstring。"""
    missing = []
    for path in _iter_python_files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, DOC_NODE_TYPES):
                continue
            doc = ast.get_docstring(node, clean=False)
            if not doc or not _has_chinese(doc):
                missing.append(f"{path.relative_to(ROOT)}:{getattr(node, 'lineno', 0)} {_node_label(node)}")
    assert not missing, "以下定义缺少中文 docstring：\n" + "\n".join(missing[:30])


def test_backend_sources_are_utf8_and_syntax_valid():
    """全部源码必须能以 UTF-8 解码并通过语法解析，避免注释写入破坏文件编码。"""
    broken = []
    for path in _iter_python_files():
        try:
            ast.parse(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, SyntaxError) as exc:
            broken.append(f"{path.relative_to(ROOT)}: {exc}")
    assert not broken, "源码编码或语法异常：\n" + "\n".join(broken[:10])


def test_critical_modules_keep_chinese_explanatory_comments():
    """关键匹配链路必须保留中文行内注释，防止稳定性说明被误删。"""
    targets = {
        "backend/app/domain/matching/rule_engine.py": 1,
        "backend/app/domain/matching/recommender_service.py": 1,
        "backend/app/infrastructure/models/gateway.py": 5,
    }
    for rel_path, minimum in targets.items():
        source = (ROOT / rel_path).read_text(encoding="utf-8")
        comments = [
            line.split("#", 1)[1]
            for line in source.splitlines()
            if "#" in line
        ]
        chinese_comments = [item for item in comments if _has_chinese(item)]
        assert len(chinese_comments) >= minimum, f"{rel_path} 中文注释数量不足：{len(chinese_comments)}"
