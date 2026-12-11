# 一键把当前项目同步到 GitHub 备份仓库
# 用法：在项目根目录执行  .\sync_to_github.ps1
# 说明：只同步源码与配置，自动排除依赖、缓存、构建产物、政策数据与本地 .env
$ErrorActionPreference = 'Continue'
$ProgressPreference = 'SilentlyContinue'

$root = $PSScriptRoot
$remote = 'https://github.com/miskiki/zhinengbangfu-docker.git'
$temp = Join-Path ([System.IO.Path]::GetTempPath()) ('aid-match-sync-' + [guid]::NewGuid().ToString('N').Substring(0, 8))

try {
    Write-Host '正在拉取云端仓库...'
    git -c http.sslBackend=openssl clone --depth 1 --branch main $remote $temp 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $temp)) { throw '无法克隆云端仓库，请检查网络或 GitHub 登录状态。' }

    $excludeDirs = @('.git', 'node_modules', '__pycache__', '.pytest_cache', 'dist', '.venv', 'venv', '.worktrees', '.superpowers', '政策文件', (Join-Path $root 'backend\storage'))
    robocopy $root $temp /MIR /R:1 /W:1 /NFL /NDL /NJH /NJS /XD $excludeDirs | Out-Null
    if ($LASTEXITCODE -ge 8) { throw "文件复制失败（robocopy 退出码 $LASTEXITCODE）。" }
    Remove-Item (Join-Path $temp 'deploy\.env') -Force -ErrorAction SilentlyContinue

    git -C $temp add -A
    $changes = git -C $temp status --porcelain
    if (-not $changes) {
        Write-Host '没有检测到变化，云端已是最新。'
        return
    }

    $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm'
    git -C $temp commit -m "chore(sync): $stamp 同步本地最新版本" 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw '提交失败。' }

    Write-Host '正在推送...'
    git -C $temp -c http.sslBackend=openssl push origin main 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw '推送失败，请检查 GitHub 登录状态（首次推送会弹窗要求登录）。' }

    Write-Host '同步完成。' -ForegroundColor Green
}
catch {
    Write-Host ('同步失败：' + $_.Exception.Message) -ForegroundColor Red
    exit 1
}
finally {
    if (Test-Path $temp) { Remove-Item $temp -Recurse -Force -ErrorAction SilentlyContinue }
}