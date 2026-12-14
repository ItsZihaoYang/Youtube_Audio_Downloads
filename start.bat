@echo off
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [错误] 未检测到 .venv 虚拟环境，请先运行 uv sync --python 3.12
    pause
    exit /b 1
)

echo ==================================================
echo   YouTube 最高音质音频自动下载器
echo   服务地址: http://127.0.0.1:8080
echo   保存目录: %~dp0downloads
echo   按 Ctrl+C 可关闭服务
echo ==================================================

start "" /b cmd /c "timeout /t 2 /nobreak >nul & start http://127.0.0.1:8080"
".venv\Scripts\python.exe" -m uvicorn youtube_dl_server:app --host 127.0.0.1 --port 8080
