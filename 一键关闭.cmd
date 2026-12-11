@echo off
setlocal
chcp 65001 >nul

set "lanip="
for /f "usebackq delims=" %%A in (`powershell.exe -NoProfile -Command "$ips = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue).Where({ $_.IPAddress -ne '127.0.0.1' -and $_.IPAddress -notlike '169.254.*' -and $_.IPAddress -notlike '198.18.*' -and $_.PrefixOrigin -ne 'WellKnown' -and $_.InterfaceAlias -notlike '*vEthernet*' -and $_.InterfaceAlias -notlike '*WSL*' -and $_.InterfaceAlias -notlike '*vgate*' -and $_.InterfaceAlias -notlike '*Docker*' -and $_.InterfaceAlias -notlike '*Virtual*' -and $_.InterfaceAlias -notlike '*VMware*' -and $_.InterfaceAlias -notlike '*Hyper-V*' -and $_.InterfaceAlias -notlike '*Mihomo*' -and $_.InterfaceAlias -notlike '*Clash*' -and $_.InterfaceAlias -notlike '*Meta*' }); $pref = @($ips).Where({ $_.IPAddress -like '192.168.*' -or $_.IPAddress -like '10.*' -or $_.IPAddress -like '172.*' }); if ($pref.Count -gt 0) { $pref[0].IPAddress } elseif ($ips.Count -gt 0) { $ips[0].IPAddress }"`) do set "lanip=%%A"

echo Stopping Aid Match services...
if defined lanip echo   Closing LAN access at http://%lanip%:5173 for colleagues.

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop_dev.ps1"
if errorlevel 1 goto failed

echo Aid Match stopped. LAN access is now closed. Policy data and logs are saved.
exit /b 0

:failed
echo Shutdown could not be verified. Check the message above and try again.
if /i not "%~1"=="--no-pause" pause
exit /b 1
