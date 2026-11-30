@echo off
setlocal
set "compose=%~dp0deploy\docker-compose.yml"

where docker >nul 2>&1
if errorlevel 1 (
    echo Docker Desktop is required. Install it and try again.
    goto failed
)

docker info >nul 2>&1
if errorlevel 1 (
    echo Starting Docker Desktop...
    docker desktop start --timeout 120
    if errorlevel 1 goto failed
)

echo Starting Aid Match (LAN mode) and waiting for its health checks...
docker compose -f "%compose%" up -d --wait --wait-timeout 120
if errorlevel 1 goto failed

for /f "delims=" %%A in ('docker compose -f "%compose%" port frontend 80') do set "address=%%A"
if not defined address goto failed
for /f "tokens=2 delims=:" %%P in ("%address%") do set "frontport=%%P"
if not defined frontport set "frontport=5173"

for /f "delims=" %%A in ('docker compose -f "%compose%" port api 8000') do set "apiaddress=%%A"
for /f "tokens=2 delims=:" %%P in ("%apiaddress%") do set "apiport=%%P"
if not defined apiport set "apiport=8000"

rem 读取一个可用的局域网 IPv4 地址，便于直接告知同事访问地址
set "lanip="
for /f "usebackq delims=" %%A in (`powershell -NoProfile -Command "(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue).Where({ $_.IPAddress -ne '127.0.0.1' -and $_.IPAddress -notlike '169.254.*' -and $_.PrefixOrigin -ne 'WellKnown' -and $_.InterfaceAlias -notlike '*vEthernet*' -and $_.InterfaceAlias -notlike '*WSL*' -and $_.InterfaceAlias -notlike '*vgate*' -and $_.InterfaceAlias -notlike '*Docker*' -and $_.InterfaceAlias -notlike '*Virtual*' -and $_.InterfaceAlias -notlike '*VMware*' -and $_.InterfaceAlias -notlike '*Hyper-V*' })[0].IPAddress"`) do set "lanip=%%A"

echo.
echo Aid Match is ready. LAN mode is enabled (0.0.0.0).
echo   Local:          http://localhost:%frontport%/
if defined lanip echo   LAN colleagues: http://%lanip%:%frontport%/
if defined lanip echo   LAN API docs:   http://%lanip%:%apiport%/docs
echo   Note: allow TCP %frontport% and %apiport% through Windows Firewall if colleagues cannot connect.
if /i not "%~1"=="--no-open" start "" "http://localhost:%frontport%/"
exit /b 0

:failed
echo Startup failed. Check the Docker message above.
if /i not "%~1"=="--no-open" pause
exit /b 1
