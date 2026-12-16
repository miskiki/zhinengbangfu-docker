param(
    [switch]$NoOpen
)

$ErrorActionPreference = "Stop"
[Console]::InputEncoding = [System.Text.Encoding]::UTF8
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

Write-Host "正在启动 知策 · 江西省智能帮扶系统（PostgreSQL 容器底座 + 本机前后端热重载）..." -ForegroundColor Green

$composeFile = Join-Path $PSScriptRoot "deploy\docker-compose.yml"
$envFile = Join-Path $PSScriptRoot "deploy\.env"
$backendDir = Join-Path $PSScriptRoot "backend"
$frontendDir = Join-Path $PSScriptRoot "frontend"
$storageDir = Join-Path $backendDir "storage"
$pidFile = Join-Path $storageDir ".aid_match_pids.json"

if (-not (Test-Path -LiteralPath $storageDir)) {
    New-Item -ItemType Directory -Path $storageDir -Force | Out-Null
}

function Resolve-AidMatchPython {
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:AID_MATCH_PYTHON) { $candidates.Add($env:AID_MATCH_PYTHON) }
    $venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
    $backendVenvPy = Join-Path $backendDir ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPy) { $candidates.Add($venvPy) }
    if (Test-Path -LiteralPath $backendVenvPy) { $candidates.Add($backendVenvPy) }

    foreach ($known in @(
        "E:\anaconda\python.exe",
        "D:\anaconda\python.exe",
        "C:\anaconda3\python.exe",
        "$HOME\anaconda3\python.exe",
        "$HOME\miniconda3\python.exe"
    )) {
        if ($known -and (Test-Path -LiteralPath $known)) {
            $candidates.Add($known)
        }
    }

    $cmdList = @(Get-Command python -All -ErrorAction SilentlyContinue)
    foreach ($c in $cmdList) {
        if ($c.Source -and ($c.Source -notlike "*WindowsApps*")) {
            $candidates.Add($c.Source)
        }
    }

    $seen = @{}
    foreach ($py in $candidates) {
        $norm = $py.ToLowerInvariant()
        if ($seen.ContainsKey($norm)) { continue }
        $seen[$norm] = $true
        try {
            & $py -c "import fastapi, uvicorn, sqlalchemy, asyncpg" *> $null
            if ($LASTEXITCODE -eq 0) {
                return $py
            }
        } catch {
            continue
        }
    }
    return $null
}

$pythonExe = Resolve-AidMatchPython
if (-not $pythonExe) {
    Write-Host "错误：未找到已安装 fastapi / uvicorn / sqlalchemy / asyncpg 的 Python 环境。" -ForegroundColor Red
    exit 1
}

$npmCmd = (Get-Command npm.cmd -ErrorAction SilentlyContinue).Source
if (-not $npmCmd -and (Test-Path -LiteralPath "C:\Program Files\nodejs\npm.cmd")) {
    $env:Path = "C:\Program Files\nodejs;" + $env:Path
    $npmCmd = "C:\Program Files\nodejs\npm.cmd"
}
if (-not $npmCmd) {
    Write-Host "错误：未检测到 Node.js / npm.cmd，请检查 Node.js 安装。" -ForegroundColor Red
    exit 1
}

$dockerCmd = (Get-Command docker -ErrorAction SilentlyContinue).Source
if (-not $dockerCmd -and (Test-Path -LiteralPath "D:\ProgramFiles\docker_desktop\resources\bin\docker.exe")) {
    $env:Path = "D:\ProgramFiles\docker_desktop\resources\bin;" + $env:Path
    $dockerCmd = "D:\ProgramFiles\docker_desktop\resources\bin\docker.exe"
}
if (-not $dockerCmd) {
    Write-Host "错误：未检测到 Docker Desktop，请先安装后再试。" -ForegroundColor Red
    exit 1
}

& $dockerCmd info *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "正在启动 Docker Desktop..." -ForegroundColor Yellow
    & $dockerCmd desktop start --timeout 120
    if ($LASTEXITCODE -ne 0) {
        Write-Host "错误：Docker Desktop 启动失败，请手动打开 Docker Desktop 后重试。" -ForegroundColor Red
        exit 1
    }
}

Write-Host "[1/3] 启动并检查 PostgreSQL 数据库容器 (aid_match_postgres)..." -ForegroundColor Cyan
if (Test-Path -LiteralPath $envFile) {
    & $dockerCmd compose -f $composeFile --env-file $envFile up -d --wait --wait-timeout 90 postgres
} else {
    & $dockerCmd compose -f $composeFile up -d --wait --wait-timeout 90 postgres
}
if ($LASTEXITCODE -ne 0) {
    Write-Host "错误：PostgreSQL 容器启动失败，请检查 Docker Desktop 状态。" -ForegroundColor Red
    exit 1
}

$pidRecord = @{}
if (Test-Path -LiteralPath $pidFile) {
    try {
        $oldObj = Get-Content -LiteralPath $pidFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($oldObj.backend_pid) { $pidRecord["backend_pid"] = [int]$oldObj.backend_pid }
        if ($oldObj.frontend_pid) { $pidRecord["frontend_pid"] = [int]$oldObj.frontend_pid }
    } catch {}
}

$utf8Bom = New-Object System.Text.UTF8Encoding($true)

$apiListening = Get-NetTCPConnection -LocalPort 8010 -State Listen -ErrorAction SilentlyContinue
if (-not $apiListening) {
    Write-Host "[2/3] 启动本机 FastAPI 后端 (端口 8010, Python: $pythonExe)..." -ForegroundColor Cyan
    $backendLauncher = Join-Path $storageDir ".run_backend.ps1"
    $backendScript = @(
        "[Console]::InputEncoding = [System.Text.Encoding]::UTF8",
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
        "`$OutputEncoding = [System.Text.Encoding]::UTF8",
        "`$Host.UI.RawUI.WindowTitle = 'AidMatch-Backend-8010'",
        "Set-Location -LiteralPath '$backendDir'",
        "& '$pythonExe' -X utf8 -m uvicorn app.main:app --host 0.0.0.0 --port 8010 --reload --reload-dir app"
    ) -join "`r`n"
    [System.IO.File]::WriteAllText($backendLauncher, $backendScript + "`r`n", $utf8Bom)
    $apiProc = Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", $backendLauncher) -WorkingDirectory $backendDir -WindowStyle Minimized -PassThru
    $pidRecord["backend_pid"] = $apiProc.Id
} else {
    Write-Host "[2/3] 本机后端已在端口 8010 运行，跳过重复启动。" -ForegroundColor DarkCyan
}

$frontListening = Get-NetTCPConnection -LocalPort 5173 -State Listen -ErrorAction SilentlyContinue
if (-not $frontListening) {
    Write-Host "[3/3] 启动本机 Vue3 前端工作台 (端口 5173, Vite 热更新)..." -ForegroundColor Cyan
    $nodeDir = Split-Path -Parent $npmCmd
    $frontendLauncher = Join-Path $storageDir ".run_frontend.ps1"
    $frontendScript = @(
        "[Console]::InputEncoding = [System.Text.Encoding]::UTF8",
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8",
        "`$OutputEncoding = [System.Text.Encoding]::UTF8",
        "`$Host.UI.RawUI.WindowTitle = 'AidMatch-Frontend-5173'",
        "`$env:Path = '$nodeDir;' + `$env:Path",
        "Set-Location -LiteralPath '$frontendDir'",
        "& '$npmCmd' run dev"
    ) -join "`r`n"
    [System.IO.File]::WriteAllText($frontendLauncher, $frontendScript + "`r`n", $utf8Bom)
    $uiProc = Start-Process -FilePath "powershell.exe" -ArgumentList @("-NoProfile", "-NoExit", "-ExecutionPolicy", "Bypass", "-File", $frontendLauncher) -WorkingDirectory $frontendDir -WindowStyle Minimized -PassThru
    $pidRecord["frontend_pid"] = $uiProc.Id
} else {
    Write-Host "[3/3] 本机前端已在端口 5173 运行，跳过重复启动。" -ForegroundColor DarkCyan
}

[System.IO.File]::WriteAllText($pidFile, ($pidRecord | ConvertTo-Json) + "`r`n", $utf8Bom)

Write-Host "正在等待前后端健康检查通过..." -ForegroundColor Cyan
$apiReady = $false
$uiReady = $false
for ($i = 0; $i -lt 30; $i++) {
    if (-not $apiReady) {
        try {
            $resp = Invoke-WebRequest -Uri "http://127.0.0.1:8010/health" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
            if ($resp.StatusCode -eq 200) { $apiReady = $true }
        } catch {}
    }
    if (-not $uiReady) {
        try {
            $uiResp = Invoke-WebRequest -Uri "http://127.0.0.1:5173/" -UseBasicParsing -TimeoutSec 2 -ErrorAction Stop
            if ($uiResp.StatusCode -eq 200) { $uiReady = $true }
        } catch {}
    }
    if ($apiReady -and $uiReady) { break }
    Start-Sleep -Seconds 1
}

if (-not ($apiReady -and $uiReady)) {
    Write-Host ("错误：服务未能在预期时间内就绪 (API=" + $apiReady + ", Frontend=" + $uiReady + ")，请展开任务栏中的 AidMatch 终端窗口查看报错信息。") -ForegroundColor Red
    exit 1
}

$lanIp = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object {
        $_.IPAddress -ne "127.0.0.1" -and
        $_.IPAddress -notlike "169.254.*" -and
        $_.IPAddress -notlike "198.18.*" -and
        $_.PrefixOrigin -ne "WellKnown" -and
        $_.InterfaceAlias -notmatch "(?i)vEthernet|WSL|vgate|Docker|Virtual|VMware|VirtualBox|Hyper-V|Loopback|Teredo|isatap| Mihomo|Clash|Meta"
    } |
    Sort-Object { if ($_.IPAddress -match "^(192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.)") { 0 } else { 1 } } |
    Select-Object -First 1).IPAddress

Write-Host ""
Write-Host "知策 · 智能帮扶系统已启动就绪（修改前后端代码保存即自动热生效）：" -ForegroundColor Green
Write-Host "  本机工作台 : http://localhost:5173/" -ForegroundColor Cyan
Write-Host "  本机 API   : http://127.0.0.1:8010/docs" -ForegroundColor Cyan
if ($lanIp) {
    Write-Host "------------------------------------------------------------------" -ForegroundColor DarkGray
    Write-Host ("  局域网工作台（同事可用）: http://" + $lanIp + ":5173/") -ForegroundColor Green
    Write-Host ("  局域网 API 文档        : http://" + $lanIp + ":8010/docs") -ForegroundColor Green
    Write-Host "------------------------------------------------------------------" -ForegroundColor DarkGray
}
Write-Host "提示：后端与前端日志窗口已最小化在任务栏；如需关闭系统请双击 一键关闭.cmd。" -ForegroundColor Yellow

if (-not $NoOpen) {
    Start-Process "http://localhost:5173/"
}
exit 0
