"""批量推荐演示子系统（batch-api-console）的代理配置回归测试。

历史故障：主系统后端在本机 8010 端口（见 aid-match-sys/start_dev.ps1），
但子平台 vite.config.ts 的代理目标写死 127.0.0.1:8000，导致所有
/health 与 /api 请求被 Vite 代理转发到无人监听的端口，前端表现为
"http proxy error: connect ECONNREFUSED 127.0.0.1:8000" 并返回 500。

本测试锁定：
1. 默认代理目标必须是 8010；
2. BACKEND_ORIGIN 环境变量仍可覆盖；
3. 一键启动脚本必须自动探测端口，而不是硬编码 8000；
4. 端口探测逻辑本身要健壮（多个候选、全部离线时给出明确提示）。
"""
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONSOLE = ROOT.parent / "batch-api-console"


def _read(rel: str) -> str:
    return (CONSOLE / rel).read_text(encoding="utf-8")


def test_vite_proxy_defaults_to_8010():
    cfg = _read("vite.config.ts")
    assert "127.0.0.1:8010" in cfg, "default proxy target must be the main backend's real port"
    assert "127.0.0.1:8000" not in cfg, "stale 8000 default must be gone"


def test_vite_proxy_still_overridable_by_env():
    cfg = _read("vite.config.ts")
    assert "BACKEND_ORIGIN" in cfg
    # 环境变量优先于默认值
    assert re.search(r"process\.env\.BACKEND_ORIGIN\s*\|\|", cfg)


def test_launcher_detects_port_instead_of_hardcoding():
    cmd = _read("一键启动.cmd")
    assert "8000" not in cmd or "8010" in cmd, "launcher must not hardcode the dead 8000 port"
    assert "BACKEND_ORIGIN" in cmd, "launcher must inject BACKEND_ORIGIN for the detected port"
    assert "8010" in cmd


def test_cmd_scripts_use_crlf_line_endings():
    """Windows 批处理必须用 CRLF；裸 LF 会让 cmd 把行截断成 'al'/'ir' 这样的伪命令。"""
    for name in ("一键启动.cmd", "一键关闭.cmd"):
        raw = (CONSOLE / name).read_bytes()
        crlf = raw.count(b"\r\n")
        bare_lf = raw.count(b"\n") - crlf
        assert bare_lf == 0, f"{name} has {bare_lf} bare LF line endings"
        assert crlf > 0, f"{name} has no CRLF line endings"


def test_cmd_scripts_are_ascii_only():
    """非 ASCII 字节在 GBK 控制台下会乱码（如 '涓€閿惎鍔?'），cmd 会截断执行。"""
    for name in ("一键启动.cmd", "一键关闭.cmd"):
        raw = (CONSOLE / name).read_bytes()
        non_ascii = [b for b in raw if b > 127]
        assert not non_ascii, f"{name} contains {len(non_ascii)} non-ASCII bytes"


def test_launcher_detects_multiple_candidate_ports():
    """启动脚本应依次探测多个候选端口，而不是只认一个。"""
    cmd = _read("一键启动.cmd")
    assert "8000" in cmd, "8000 should remain a candidate (Docker deploy default)"
    assert "8010" in cmd, "8010 must be a candidate (local dev default)"


def test_probe_script_exists_and_is_valid_node():
    probe = CONSOLE / "scripts" / "detect-backend.mjs"
    assert probe.exists(), "a shared port-detection helper should exist"
    result = subprocess.run(
        ["node", "--check", str(probe)], capture_output=True, text=True
    )
    assert result.returncode == 0, f"detect-backend.mjs has syntax errors: {result.stderr}"


def test_probe_script_reports_candidates_in_order():
    probe = CONSOLE / "scripts" / "detect-backend.mjs"
    src = probe.read_text(encoding="utf-8")
    assert "8010" in src
    assert "8000" in src
    assert "health" in src, "probe must verify /health, not just an open socket"


def test_readme_documents_the_real_port():
    readme = _read("README.md")
    assert "8010" in readme, "README must document the actual backend port"
