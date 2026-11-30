Write-Host "正在启动 知策 · 江西省智能帮扶系统 (后端 FastAPI + 前端 Vue3 V4)..." -ForegroundColor Green

# 局域网模式：后端显式监听 0.0.0.0；前端 npm run dev 已通过 --host 0.0.0.0 监听所有网卡。
$backendDir = Join-Path $PSScriptRoot 'backend'
$frontendDir = Join-Path $PSScriptRoot 'frontend'

Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$backendDir'; python -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload"
Start-Process powershell -ArgumentList "-NoExit", "-Command", "cd '$frontendDir'; npm run dev"

# 取一个可用的局域网 IPv4 地址，方便直接告诉同事访问地址
$lanIp = (Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
    Where-Object {
        $_.IPAddress -ne '127.0.0.1' -and
        $_.IPAddress -notlike '169.254.*' -and
        $_.PrefixOrigin -ne 'WellKnown' -and
        $_.InterfaceAlias -notmatch '(?i)vEthernet|WSL|vgate|Docker|Virtual|VMware|VirtualBox|Hyper-V|Loopback|Teredo|isatap'
    } |
    Sort-Object { if ($_.IPAddress -match '^(192\.168\.|10\.|172\.(1[6-9]|2\d|3[01])\.)') { 0 } else { 1 } } |
    Select-Object -First 1).IPAddress

Write-Host "后端 API 地址（本机）: http://127.0.0.1:8000/docs" -ForegroundColor Cyan
Write-Host "前端 V4 工作台（本机）: http://localhost:5173" -ForegroundColor Cyan
if ($lanIp) {
    Write-Host "------------------------------------------------------------------" -ForegroundColor DarkGray
    Write-Host "局域网访问（同事可用）:" -ForegroundColor Green
    Write-Host "  工作台  http://$lanIp`:5173" -ForegroundColor Green
    Write-Host "  API     http://$lanIp`:8000/docs" -ForegroundColor Green
    Write-Host "------------------------------------------------------------------" -ForegroundColor DarkGray
}
Write-Host "提示：若同事无法访问，请在 Windows 防火墙放行 TCP 5173 与 8000 入站端口。" -ForegroundColor Yellow
