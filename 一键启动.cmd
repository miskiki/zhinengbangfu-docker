@echo off
setlocal
chcp 65001 >nul
set "frontport=5173"
set "apiport=8010"

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_dev.ps1" -NoOpen
if errorlevel 1 goto failed

set "lanip="
for /f "usebackq delims=" %%A in (`powershell.exe -NoProfile -Command "$ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue).Where({ $_.IPAddress -ne '127.0.0.1' -and $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -notlike '198.18.*' -and $_.PrefixOrigin -ne 'WellKnown' -and $_.InterfaceAlias -notlike '*vEthernet*' -and $_.InterfaceAlias -notlike '*WSL*' -and $_.InterfaceAlias -notlike '*vgate*' -and $_.InterfaceAlias -notlike '*Docker*' -and $_.InterfaceAlias -notlike '*Virtual*' -and $_.InterfaceAlias -notlike '*VMware*' -and $_.InterfaceAlias -notlike '*Hyper-V*' -and $_.InterfaceAlias -notlike '*Mihomo*' -and $_.InterfaceAlias -notlike '*Clash*' -and $_.InterfaceAlias -notlike '*Meta*' }); $pref = @($ips).Where({ $_.IPAddress -like '192.168.*' -or $_.IPAddress -like '10.*' -or $_.IPAddress -like '172.*' }); if ($pref.Count -gt 0) { $pref[0].IPAddress } elseif ($ips.Count -gt 0) { $ips[0].IPAddress }"`) do set "lanip=%%A"

echo.
echo Aid Match is ready. LAN mode is enabled (0.0.0.0).
echo   Local:          http://localhost:%frontport%/
if defined lanip echo   LAN colleagues: http://%lanip%:%frontport%/
if defined lanip echo   LAN API docs:   http://%lanip%:%apiport%/docs
echo   Note: allow TCP %frontport% and %apiport% through Windows Firewall if colleagues cannot connect.
if /i not "%~1"=="--no-open" start "" "http://localhost:%frontport%/"
exit /b 0

:failed
echo Startup failed. Check the output above.
if /i not "%~1"=="--no-open" pause
exit /b 1
