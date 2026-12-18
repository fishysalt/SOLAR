@echo off
chcp 65001 >nul
setlocal EnableExtensions DisableDelayedExpansion
title SOLAR_MA 一键启动器
cd /d "%~dp0"
set "ROOT=%~dp0"
if "%ROOT:~-1%"=="\" set "ROOT=%ROOT:~0,-1%"

rem ============================================================
rem 1. 加载各 Agent 的本地 .env（不打印任何密钥值；非 ASCII 键/用户名密码自动跳过）
rem ============================================================
call :load_env "%ROOT%\.env"
call :load_env "%ROOT%\conductor\.env"
call :load_env "%ROOT%\creator\.env"
call :load_env "%ROOT%\scavenger\.env"
call :load_env "%ROOT%\engineer\.env"
if exist "%ROOT%\judge\.env" call :load_env "%ROOT%\judge\.env"

rem ============================================================
rem 2. 统一运行环境变量
rem ============================================================
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUNBUFFERED=1"
if not defined SOLAR_DISABLE_REDIS set "SOLAR_DISABLE_REDIS=1"
set "SOLAR_UVICORN_RELOAD=0"
rem 确保新能力开启
set "SOLAR_DISABLE_MCP_BROKER=0"
set "SOLAR_DISABLE_ENGINEER_MCP=0"
set "SOLAR_DISABLE_JUDGE_SCORING=0"
set "SOLAR_DISABLE_JUDGE_WORKER=0"
set "CONDUCTOR_API_URL=http://localhost:7860"
set "CREATOR_API_URL=http://localhost:7861"
set "SCAVENGER_API_URL=http://localhost:7862"
set "ENGINEER_API_URL=http://localhost:7863"
set "JUDGE_API_URL=http://localhost:7865"

rem ============================================================
rem 3. 定位 Python（优先项目 venv）
rem ============================================================
set "PYTHON_EXE="
if exist "%ROOT%\SOLAR\Scripts\python.exe" set "PYTHON_EXE=%ROOT%\SOLAR\Scripts\python.exe"
if not defined PYTHON_EXE (
    where python >nul 2>nul && set "PYTHON_EXE=python"
)
if not defined PYTHON_EXE (
    echo [错误] 未找到 Python：请确认 %ROOT%\SOLAR\Scripts\python.exe 存在或 python 在 PATH 中。
    pause
    exit /b 1
)

set "PRESET_CHOICE=%~1"
if defined PRESET_CHOICE (
    set "CHOICE=%PRESET_CHOICE%"
    goto dispatch_choice
)

:menu
cls
echo ============================================================
echo                 SOLAR_MA 一键启动器
echo ============================================================
echo   1. 全部启动（Conductor + Creator + Scavenger + Engineer + Judge）
echo   2. 仅启动 Conductor（API + UI）
echo   3. 仅启动 Creator（API + UI）
echo   4. 仅启动 Scavenger（API + UI）
echo   5. 仅启动 Engineer（API + UI）
echo   6. 仅启动 Judge（API）
echo   7. 核心五件套（Conductor + Creator + Scavenger + Analyst + Engineer，不含 Judge）
echo   8. 全部仅启动 API（不启动任何 UI）
echo   9. 仅启动 Conductor API（不启动 UI）
echo  10. 查看服务列表 / 端口占用 / 关键环境变量状态
echo  11. 仅启动 Analyst（API + UI）
echo   0. 退出
echo ============================================================
set "CHOICE="
set "LAUNCH_ARGS="
set "OPEN_URL="
set /p "CHOICE=请输入选项编号并回车: "
if not defined CHOICE goto menu
set "CHOICE=%CHOICE: =%"
:dispatch_choice
if "%CHOICE%"=="0" exit /b 0
if "%CHOICE%"=="1" (
    set "LAUNCH_ARGS=--all"
    set "OPEN_URL=http://localhost:7960"
    goto run
)
if "%CHOICE%"=="2" (
    set "LAUNCH_ARGS=--conductor"
    set "OPEN_URL=http://localhost:7960"
    goto run
)
if "%CHOICE%"=="3" (
    set "LAUNCH_ARGS=--creator"
    set "OPEN_URL=http://localhost:7961"
    goto run
)
if "%CHOICE%"=="4" (
    set "LAUNCH_ARGS=--scavenger"
    set "OPEN_URL=http://localhost:7962"
    goto run
)
if "%CHOICE%"=="5" (
    set "LAUNCH_ARGS=--engineer"
    set "OPEN_URL=http://localhost:7963"
    goto run
)
if "%CHOICE%"=="6" (
    set "LAUNCH_ARGS=--judge"
    goto run
)
if "%CHOICE%"=="7" (
    set "LAUNCH_ARGS=--conductor --creator --scavenger --analyst --engineer"
    set "OPEN_URL=http://localhost:7960"
    goto run
)
if "%CHOICE%"=="8" (
    set "LAUNCH_ARGS=--all --api-only"
    goto run
)
if "%CHOICE%"=="9" (
    set "LAUNCH_ARGS=--conductor --api-only"
    goto run
)
if "%CHOICE%"=="10" goto status
if "%CHOICE%"=="11" (
    set "LAUNCH_ARGS=--analyst"
    set "OPEN_URL=http://localhost:7964"
    goto run
)
echo.
echo [提示] 无效选项，请重新输入。
ping -n 2 127.0.0.1 >nul
goto menu

:status
cls
echo ============================================================
echo SOLAR_MA 服务与端口状态
echo ============================================================
echo --- 监听端口 ---
for %%P in (7860 7861 7862 7863 7864 7865 7960 7961 7962 7963 7964) do (
    netstat -ano -p TCP | findstr /R /C:":%%P .*LISTENING" >nul
    if errorlevel 1 (
        echo   端口 %%P : 空闲
    ) else (
        echo   端口 %%P : 已监听
    )
)
echo.
echo --- 服务列表 ---
"%PYTHON_EXE%" launch.py --list
echo.
echo --- 关键开发平台环境变量（仅显示是否设置，不显示值）---
call :check_var DEEPSEEK_API_KEY
call :check_var DASHSCOPE_API_KEY
call :check_var BAILIAN_WORKSPACE_ID
call :check_var TENCENTCLOUD_SECRET_ID
call :check_var TENCENTCLOUD_SECRET_KEY
call :check_var TENCENTCLOUD_REGION
call :check_var APPBUILDER_API_KEY
call :check_var API_KEY
echo.
echo --- 前端入口 ---
echo   Conductor: http://localhost:7960
echo   Creator:   http://localhost:7961
echo   Scavenger: http://localhost:7962
echo   Engineer:  http://localhost:7963
echo   Analyst:   http://localhost:7964
echo.
if defined PRESET_CHOICE exit /b 0
pause
goto menu

:run
echo.
echo ============================================================
echo 正在启动 SOLAR_MA：%LAUNCH_ARGS%
echo 前端界面：%OPEN_URL%
echo 提示：关闭窗口或按 Ctrl+C 停止服务
echo ============================================================
echo.
echo 环境变量已加载检查（仅显示是否设置）：
call :check_var DEEPSEEK_API_KEY
call :check_var DASHSCOPE_API_KEY
call :check_var BAILIAN_WORKSPACE_ID
call :check_var TENCENTCLOUD_SECRET_ID
call :check_var TENCENTCLOUD_REGION
echo.
if defined OPEN_URL if not defined SOLAR_START_NO_BROWSER call :open_browser "%OPEN_URL%"
"%PYTHON_EXE%" launch.py %LAUNCH_ARGS%
echo.
echo ============================================================
echo SOLAR_MA 服务已退出。
echo ============================================================
pause
exit /b 0

rem ============================================================
rem 子程序：加载 .env（仅 ASCII 变量名，不输出值）
rem ============================================================
:load_env
if not exist "%~1" exit /b 0
for /f "usebackq tokens=1,* delims==" %%a in ("%~1") do call :load_env_line "%%~a" "%%~b"
exit /b 0

:load_env_line
set "KEY=%~1"
set "VAL=%~2"
if not defined KEY exit /b 0
for /f "tokens=* delims= " %%k in ("%KEY%") do set "KEY=%%k"
if not defined KEY exit /b 0
if "%KEY:~0,1%"=="#" exit /b 0
echo %KEY%| findstr /r "^[A-Za-z_][A-Za-z0-9_]*$" >nul || exit /b 0
for /f "tokens=* delims= " %%v in ("%VAL%") do set "VAL=%%v"
if defined VAL set "VAL=%VAL:"=%"
if defined VAL set "%KEY%=%VAL%"
exit /b 0

:check_var
if not defined %~1 (
    echo   [未设置] %~1
) else (
    echo   [已设置] %~1
)
exit /b 0

:open_browser
start "" /min cmd /c "ping -n 13 127.0.0.1 >nul & start %~1"
exit /b 0
