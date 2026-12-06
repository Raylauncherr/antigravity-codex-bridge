@echo off
chcp 65001 >nul
echo ============================================================
echo   Local Antigravity ^<^-^> Official Codex MCP Bridge 一键安装
echo ============================================================
echo.

where python >nul 2>nul
if %errorlevel%==0 (
    python "%~dp0install.py" %*
    goto :done
)

where py >nul 2>nul
if %errorlevel%==0 (
    py -3 "%~dp0install.py" %*
    goto :done
)

echo [ERROR] 未检测到 Python 3.11+，请先安装 Python 并勾选 "Add python.exe to PATH"。
echo 下载地址：https://www.python.org/downloads/

:done
echo.
pause
