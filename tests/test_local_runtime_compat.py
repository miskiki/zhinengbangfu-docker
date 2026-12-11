import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "backend"))

from app.config import resolve_default_database_url
from app.api.v1.endpoints import resolve_policy_file_path


def test_resolve_default_database_url_reads_deploy_env(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("USE_SQLITE", raising=False)
    monkeypatch.delenv("POSTGRES_PASSWORD", raising=False)
    monkeypatch.delenv("POSTGRES_USER", raising=False)
    monkeypatch.delenv("POSTGRES_DB", raising=False)
    monkeypatch.delenv("POSTGRES_HOST", raising=False)
    monkeypatch.delenv("POSTGRES_PORT", raising=False)

    base_dir = tmp_path / "backend"
    deploy_env = tmp_path / "deploy" / ".env"
    deploy_env.parent.mkdir(parents=True, exist_ok=True)
    deploy_env.write_text("POSTGRES_PASSWORD=my_secret_pw\n", encoding="utf-8")

    url = resolve_default_database_url(
        base_dir,
        deploy_env_path=deploy_env,
        running_under_pytest=False,
    )
    assert url == "postgresql+asyncpg://aid_admin:my_secret_pw@127.0.0.1:5432/aid_match_db"

    # 测试环境下自动保持 SQLite 隔离，不误连生产/本地 PostgreSQL 容器
    pytest_url = resolve_default_database_url(
        base_dir,
        deploy_env_path=deploy_env,
        running_under_pytest=True,
    )
    assert pytest_url.startswith("sqlite+aiosqlite:///")

    # 显式指定 DATABASE_URL 时最高优先级生效
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@dbhost:5433/custom")
    explicit_url = resolve_default_database_url(
        base_dir,
        deploy_env_path=deploy_env,
        running_under_pytest=True,
    )
    assert explicit_url == "postgresql+asyncpg://u:p@dbhost:5433/custom"


def test_resolve_policy_file_path_maps_container_legacy_paths(tmp_path: Path):
    originals = tmp_path / "originals"
    attachments = tmp_path / "attachments"
    originals.mkdir(parents=True, exist_ok=True)
    attachments.mkdir(parents=True, exist_ok=True)

    excel_file = originals / "FILE_59DFCA4C79_fe2fbb04b57f.xlsx"
    excel_file.write_bytes(b"xlsx-bytes")

    pdf_file = attachments / "ATT_1234567890.pdf"
    pdf_file.write_bytes(b"pdf-bytes")

    resolved_excel = resolve_policy_file_path(
        "/data/storage/originals/FILE_59DFCA4C79_fe2fbb04b57f.xlsx",
        file_role="PRIMARY",
        storage_root=tmp_path,
    )
    assert resolved_excel == excel_file

    resolved_pdf = resolve_policy_file_path(
        "/data/storage/attachments/ATT_1234567890.pdf",
        file_role="ATTACHMENT",
        storage_root=tmp_path,
    )
    assert resolved_pdf == pdf_file

    missing_target = resolve_policy_file_path(
        "/data/storage/originals/FILE_MISSING.xlsx",
        file_role="PRIMARY",
        storage_root=tmp_path,
    )
    assert missing_target == originals / "FILE_MISSING.xlsx"


def test_windows_scripts_encoding_and_powershell_syntax():
    import shutil
    import subprocess

    for ps_name in ("start_dev.ps1", "stop_dev.ps1"):
        ps_path = PROJECT_ROOT / ps_name
        raw = ps_path.read_bytes()
        # Windows PowerShell 5.1 要求 UTF-8 with BOM 才能按 UTF-8 解析中文且不吞引号
        assert raw.startswith(b"\xef\xbb\xbf"), f"{ps_name} must start with UTF-8 BOM"
        text = raw[3:].decode("utf-8")
        assert "\r\n" in text and "\n" not in text.replace("\r\n", ""), f"{ps_name} must use CRLF"

    for cmd_name in ("一键启动.cmd", "一键关闭.cmd"):
        cmd_path = PROJECT_ROOT / cmd_name
        raw = cmd_path.read_bytes()
        # .cmd 使用纯 ASCII + CRLF + chcp 65001，彻底杜绝 cmd.exe 代码页偏移与乱码
        text = raw.decode("ascii")
        assert "chcp 65001 >nul" in text, f"{cmd_name} must switch codepage to 65001"
        assert "\r\n" in text and "\n" not in text.replace("\r\n", ""), f"{cmd_name} must use CRLF"

    pwsh = shutil.which("powershell.exe")
    if pwsh:
        for ps_name in ("start_dev.ps1", "stop_dev.ps1"):
            ps_path = PROJECT_ROOT / ps_name
            res = subprocess.run(
                [
                    pwsh,
                    "-NoProfile",
                    "-Command",
                    f"$t=$null;$e=$null;[System.Management.Automation.Language.Parser]::ParseFile('{ps_path}',[ref]$t,[ref]$e)>$null;exit $e.Count",
                ],
                capture_output=True,
            )
            assert res.returncode == 0, f"{ps_name} failed PowerShell parser check"
