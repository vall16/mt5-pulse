@echo off
chcp 65001 >nul
title Configura dump di crash - richiede amministratore

REM ============================================================
REM  Abilita dump utilizzabili per i BSOD (CRITICAL_PROCESS_DIED,
REM  UNEXPECTED_STORE_EXCEPTION, KERNEL_IN_PAGE_ERROR, ...).
REM  Doppio click -> richiede UAC -> applica -> chiede il riavvio.
REM ============================================================

net session >nul 2>&1
if %errorlevel% NEQ 0 (
    echo [!] Elevazione richiesta: conferma la finestra UAC...
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

set "CC=HKLM\SYSTEM\CurrentControlSet\Control\CrashControl"
set "MM=HKLM\SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management"

echo.
echo [1/4] Configurazione dump...
reg add "%CC%" /v CrashDumpEnabled /t REG_DWORD /d 7 /f >nul
reg add "%CC%" /v Overwrite      /t REG_DWORD /d 1 /f >nul
reg add "%CC%" /v LogEvent       /t REG_DWORD /d 1 /f >nul
reg add "%CC%" /v AutoReboot     /t REG_DWORD /d 0 /f >nul
reg add "%CC%" /v DumpFile       /t REG_EXPAND_SZ /d "%%SystemRoot%%\MEMORY.DMP" /f >nul
reg add "%CC%" /v MinidumpDir    /t REG_EXPAND_SZ /d "%%SystemRoot%%\Minidump" /f >nul
if not exist C:\Windows\Minidump mkdir C:\Windows\Minidump

echo [2/4] Pagefile su C: da 16 a 24 GB (serve per il dump con 16 GB di RAM)...
reg add "%MM%" /v PagingFiles /t REG_MULTI_SZ /d "C:\pagefile.sys 16384 24576" /f >nul

echo [3/4] Verifica valori:
reg query "%CC%" /v CrashDumpEnabled
reg query "%CC%" /v AutoReboot
reg query "%CC%" /v DumpFile
reg query "%MM%" /v PagingFiles

echo.
echo [!] AutoReboot = 0: dopo un BSOD il PC RESTA sulla schermata blu.
echo     Dovrai spegnerlo/riavviarlo a mano (cosi il dump finisce di scriversi).
echo.
choice /c YN /n /m "Riavviare ora per applicare? [Y/N]: "
if errorlevel 2 goto :fine
shutdown /r /t 10 /c "Applicazione configurazione dump di crash"

:fine
echo.
echo Fatto. Al prossimo BSOD controlla C:\Windows\MEMORY.DMP e C:\Windows\Minidump\.
pause
