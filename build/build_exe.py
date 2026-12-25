"""
生成 ..\发布\快传.exe
第一次用：  python -m venv venv
            venv\Scripts\python -m pip install pyinstaller
之后：      venv\Scripts\python build_exe.py
（用独立 venv，避免 Anaconda 里旧的 pathlib 包让 PyInstaller 报错）
"""
import os, shutil, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)

subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile", "--console",
                "--name", "QuickTransfer", "--icon", "icon.ico",
                "--exclude-module", "tkinter", "--exclude-module", "_tkinter",
                "--add-data", "qt_marker.txt" + os.pathsep + ".",   # 标记解压文件夹，供下次启动清理残留
                "--distpath", "dist", "--workpath", "work", "--specpath", ".",
                os.path.join(ROOT, "quicktransfer.py")], check=True, cwd=HERE)
os.makedirs(os.path.join(ROOT, "发布"), exist_ok=True)
out = os.path.join(ROOT, "发布", "快传.exe")
shutil.copy(os.path.join(HERE, "dist", "QuickTransfer.exe"), out)
print("EXE ->", out, os.path.getsize(out), "bytes")
