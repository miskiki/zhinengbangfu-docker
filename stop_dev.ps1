$ErrorActionPreference = "Continue"
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

Write-Host "正在停止 知策 · 江西省智能帮扶系统..." -ForegroundColor Yellow

$composeFile = Join-Path $PSScriptRoot "deploy\docker-compose.yml"
$envFile = Join-Path $PSScriptRoot "deploy\.env"
$backendDir = Join-Path $PSScriptRoot "backend"
$frontendDir = Join-Path $PSScriptRoot "frontend"
$storageDir = Join-Path $backendDir "storage"
$pidFile = Join-Path $storageDir ".aid_match_pids.json"

function Stop-PidTree([int]$TargetPid) {
    if ($TargetPid -le 4 -or $TargetPid -eq $PID) { return }
    & taskkill.exe /PID $TargetPid /T /F *> $null
}

# 1. 优先按启动时记录的窗口 PID 终止整棵进程树（连同任务栏最小化窗口一起关闭）
if (Test-Path -LiteralPath $pidFile) {
    try {
        $saved = Get-Content -LiteralPath $pidFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($saved.backend_pid) { Stop-PidTree ([int]$saved.backend_pid) }
        if ($saved.frontend_pid) { Stop-PidTree ([int]$saved.frontend_pid) }
    } catch {}
    Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
}

# 2. 扫描命令行匹配本项目的残留进程（涵盖手动启动或 reloader 父子进程）
$allProcs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
$procById = @{}
foreach ($p in $allProcs) {
    $procById[[int]$p.ProcessId] = $p
}

foreach ($p in $allProcs) {
    if ([int]$p.ProcessId -eq $PID) { continue }
    $cmd = [string]$p.CommandLine
    if (-not $cmd) { continue }
    $isBackend = ($cmd -match "uvicorn\s+app\.main:app" -and $cmd -match "8010") -or ($cmd -like "*.run_backend.ps1*")
    $isFrontend = ($cmd -like "*.run_frontend.ps1*") -or (($cmd -like "*$frontendDir*") -and ($cmd -match "vite|npm"))
    if ($isBackend -or $isFrontend) {
        Stop-PidTree ([int]$p.ProcessId)
    }
}

# 3. 兜底清理仍占用 8010 / 5173 监听端口的进程及其同源父进程
for ($round = 0; $round -lt 6; $round++) {
    $listeners = @(Get-NetTCPConnection -LocalPort 8010, 5173 -State Listen -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique)
    if ($listeners.Count -eq 0) { break }
    $allProcs = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)
    $procById = @{}
    foreach ($p in $allProcs) { $procById[[int]$p.ProcessId] = $p }
    foreach ($lpid in $listeners) {
        $cur = [int]$lpid
        for ($depth = 0; $depth -lt 4; $depth++) {
            if (-not $procById.ContainsKey($cur)) { break }
            $parentId = [int]$procById[$cur].ParentProcessId
            if (-not $procById.ContainsKey($parentId) -or $parentId -eq $PID) { break }
            $parentName = ([string]$procById[$parentId].Name).ToLowerInvariant()
            if ($parentName -in @("python.exe", "node.exe", "cmd.exe")) {
                $cur = $parentId
            } else {
                break
            }
        }
        Stop-PidTree $cur
        Stop-PidTree ([int]$lpid)
    }
    Start-Sleep -Milliseconds 500
}

# 4. 停止 PostgreSQL 容器（保留数据库卷与本地原件）
$dockerCmd = (Get-Command docker -ErrorAction SilentlyContinue).Source
if (-not $dockerCmd -and (Test-Path -LiteralPath "D:\ProgramFiles\docker_desktop\resources\bin\docker.exe")) {
    $env:Path = "D:\ProgramFiles\docker_desktop\resources\bin;" + $env:Path
    $dockerCmd = "D:\ProgramFiles\docker_desktop\resources\bin\docker.exe"
}
if ($dockerCmd) {
    & $dockerCmd info *> $null
    if ($LASTEXITCODE -eq 0) {
        Write-Host "正在停止 PostgreSQL 容器 (保留数据库数据卷)..." -ForegroundColor Cyan
        if (Test-Path -LiteralPath $envFile) {
            & $dockerCmd compose -f $composeFile --env-file $envFile stop postgres
        } else {
            & $dockerCmd compose -f $composeFile stop postgres
        }
    }
}

$remain = @(Get-NetTCPConnection -LocalPort 8010, 5173 -State Listen -ErrorAction SilentlyContinue)
if ($remain.Count -gt 0) {
    Write-Host "警告：端口 8010 或 5173 仍有残留监听，请尝试右键以管理员身份运行关闭脚本。" -ForegroundColor Red
    exit 1
}

Write-Host "本机前后端服务与 PostgreSQL 容器已全部停止，政策数据、数据库卷与日志已安全保留。" -ForegroundColor Green
exit 0
