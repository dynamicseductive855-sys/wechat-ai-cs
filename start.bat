@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
cd /d "%~dp0"

echo ============================================
echo   微信 AI 客服系统 - 一键启动
echo ============================================
echo.

where py >nul 2>nul
if errorlevel 1 (
    echo [错误] 没有找到 py 启动器，请先安装 Python 3.10 以上版本。
    echo        安装时请勾选 "Add Python to PATH"。
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 首次运行，正在创建虚拟环境 .venv ...
    py -3 -m venv .venv
    if errorlevel 1 (
        echo [错误] 创建虚拟环境失败。
        pause
        exit /b 1
    )
) else (
    echo [1/3] 已检测到虚拟环境 .venv
)

echo [2/3] 正在检查并安装依赖（首次会慢一点，请耐心等待）...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 (
    echo [错误] 依赖安装失败，请检查网络后重试。
    pause
    exit /b 1
)

echo [3/3] 正在启动服务，浏览器稍后会自动打开 http://127.0.0.1:8000
start "" cmd /c "timeout /t 4 >nul & start "" http://127.0.0.1:8000"

".venv\Scripts\python.exe" -m uvicorn app.main:app --host 127.0.0.1 --port 8000
echo.
echo 服务已停止。如果上面有报错信息，请截图发给技术支持。
pause
