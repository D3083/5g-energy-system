@echo off
chcp 65001 >nul
cd /d %~dp0
echo 正在安装依赖...
pip install -r requirements.txt
echo.
echo 启动系统：http://127.0.0.1:5000
echo 内置管理员：su_1 / 123456 ，su_2 / 123456
python app.py
pause
