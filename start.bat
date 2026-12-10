@echo off
chcp 65001 >nul
REM 车辆信息协作应用启动脚本（Windows）
cd /d "%~dp0"

echo 正在检查 Python 环境...
where python >nul 2>nul
if errorlevel 1 (
    echo 错误：未找到 python，请先安装 Python 3.8 或更高版本。
    pause
    exit /b 1
)

echo 正在安装依赖...
python -m pip install -r requirements.txt -q

echo 正在启动服务...
echo 启动后，在同一局域网的设备浏览器中输入：http://本机IP:8000
echo 按 Ctrl+C 可停止服务。
python -m uvicorn app:app --host 0.0.0.0 --port 8000
pause
