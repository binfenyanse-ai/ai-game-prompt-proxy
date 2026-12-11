@echo off
chcp 65001 >nul
setlocal
set PY=.\python\python.exe
set PIP=.\python\python.exe -m pip
set INSTALLED_FLAG=installed.flag

if not exist %INSTALLED_FLAG% (
    echo ======================================
    echo 首次运行：离线安装项目依赖
    echo ======================================
    %PIP% install --no-index --find-links=./wheels -r requirements.txt
    echo ok > %INSTALLED_FLAG%
    echo.
    echo 依赖安装完成！
)

echo.
echo 启动 ai-game-prompt-proxy WebUI
echo 浏览器访问： http://127.0.0.1:4000
echo 关闭本窗口即可停止服务
echo.

%PY% proxy_webui_v3.py
pause


