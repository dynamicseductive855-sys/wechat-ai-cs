@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================================
echo   微信 4.2 群聊桥接器（把真实微信消息接进 AI 客服）
echo ============================================================
echo.

if not exist "%~dp0.venv\Scripts\python.exe" (
  echo [1/3] 没找到 .venv 虚拟环境。
  echo       请先在本目录执行一次：  py -3 -m venv .venv
  echo       然后执行：  .venv\Scripts\python.exe -m pip install -r requirements.txt
  echo       以及：      .venv\Scripts\python.exe -m pip install wechatauto-replica
  echo.
  pause
  exit /b 3
)

echo [1/3] 检查桥接依赖 wechatauto-replica ...
"%~dp0.venv\Scripts\python.exe" -c "import wechatauto" >nul 2>&1
if errorlevel 1 (
  echo       未安装。请在命令行手动执行：
  echo         .venv\Scripts\python.exe -m pip install wechatauto-replica
  echo       ^(不自动安装：装错了包版本会直接影响微信登录，必须你自己确认^)
  echo.
  pause
  exit /b 3
)

echo [2/3] 检查配置文件 bridge_config.json ...
if not exist "%~dp0bridge_config.json" (
  copy /y "%~dp0bridge_config.example.json" "%~dp0bridge_config.json" >nul
  echo       已从模板生成 bridge_config.json。
  echo       请先用记事本打开它，把 "listen_chats" 改成你要监听的群名，
  echo       例如： "listen_chats": ["朋友测试群"]
  echo       填好后重新双击本脚本。
  echo.
  notepad "%~dp0bridge_config.json"
  pause
  exit /b 0
)

echo [3/3] 启动前请确认：
echo       - 电脑端微信已登录【测试小号】（不是主号！）
echo       - AI 客服服务已启动（双击 start.bat，地址 http://127.0.0.1:8000）
echo.
echo   演示模式（只打印 AI 回复、不真的发到微信）：
echo       start_wechat_bridge.bat --dry-run
echo   真正发送（配置里 dry_run=true 时也可用下面的参数覆盖）：
echo       start_wechat_bridge.bat --live
echo.
pause

"%~dp0.venv\Scripts\python.exe" -X utf8 -m app.bridges.wechatauto_bridge %*

echo.
echo 桥接器已退出。
pause
endlocal
