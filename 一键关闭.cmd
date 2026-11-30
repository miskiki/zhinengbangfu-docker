@echo off
setlocal
set "compose=%~dp0deploy\docker-compose.yml"

where docker >nul 2>&1
if errorlevel 1 goto failed

docker info >nul 2>&1
if errorlevel 1 (
    echo Docker is unavailable. Open Docker Desktop to verify the service status.
    goto failed
)

rem 与启动脚本保持一致的局域网地址解析，便于确认关闭前的访问入口
set "lanip="
for /f "usebackq delims=" %%A in (`powershell -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue).Where({ $_.IPAddress -ne '127.0.0.1' -and $_.IPAddress -notlike '169.254.*' -and $_.PrefixOrigin -ne 'WellKnown' -and $_.InterfaceAlias -notlike '*vEthernet*' -and $_.InterfaceAlias -notlike '*WSL*' -and $_.InterfaceAlias -notlike '*vgate*' -and $_.InterfaceAlias -notlike '*Docker*' -and $_.InterfaceAlias -notlike '*Virtual*' -and $_.InterfaceAlias -notlike '*VMware*' -and $_.InterfaceAlias -notlike '*Hyper-V*' })[0].IPAddress"`) do set "lanip=%%A"

echo Stopping Aid Match services...
if defined lanip echo   Closing LAN access at http://%lanip%:5173 for colleagues.
docker compose -f "%compose%" stop
if errorlevel 1 goto failed

echo Aid Match stopped. LAN access is now closed. Policy data and logs are saved.
exit /b 0

:failed
echo Shutdown could not be verified. Check Docker Desktop and try again.
if /i not "%~1"=="--no-pause" pause
exit /b 1
