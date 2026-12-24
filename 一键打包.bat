@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ============================================
echo   MCOn-line - 一键打包
echo   (单文件 exe，openp2p.exe 内置)
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 没有找到 python，请先安装 Python 3.9-3.13 并勾选 Add to PATH
    pause
    exit /b 1
)

if not exist "openp2p.exe" (
    echo [错误] 当前目录缺少 openp2p.exe
    pause
    exit /b 1
)

if not exist "icon.ico" (
    echo [警告] 没有 icon.ico，打出来的 exe 将没有自定义图标（不影响使用）
)

echo [1/3] 检查依赖 ...
python -m pip install "flet==0.28.3" "flet-desktop==0.28.3" pyinstaller --disable-pip-version-check -q
if errorlevel 1 (
    echo [错误] 依赖安装失败，检查网络或 pip 源
    pause
    exit /b 1
)

echo [2/3] 清理旧产物 ...
if exist "..\dist" rmdir /s /q "..\dist" 2>nul
if exist "..\build" rmdir /s /q "..\build" 2>nul
if exist "main.spec" del /q "main.spec" 2>nul

echo [3/3] 开始打包（约 1-3 分钟，请勿关闭窗口）...
python -m PyInstaller -F -w --name MConVexl -i icon.ico main.py --add-data "openp2p.exe;." --add-data "icon.ico;." --add-data "icon.png;." --collect-all flet_desktop --hidden-import mod_align --hidden-import ui_kit --distpath "..\dist" --workpath "..\build" --clean --noconfirm
if errorlevel 1 (
    echo.
    echo [失败] 打包出错，请把上面的红字发出来
    pause
    exit /b 1
)

echo.
if exist "..\dist\MConVexl.exe" (
    echo [成功] 已生成：%cd%\..\dist\MConVexl.exe
    echo 把这个 MConVexl.exe 单独发给朋友即可。
) else (
    echo [异常] 没找到 dist\MConVexl.exe，请检查上面的输出
)
echo.
pause
