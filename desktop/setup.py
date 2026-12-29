"""Ставит программу на компьютер: python desktop/setup.py [папка]. Повторный запуск ничего не портит, база остаётся."""
import subprocess
import sys
from pathlib import Path

HOME = Path(sys.argv[1] if len(sys.argv) > 1 else Path.home() / "Leadgen Desktop")
REPO = "https://github.com/qnster/leadgen.git"
code, py = HOME / "app", HOME / "venv/Scripts/python.exe"
HOME.mkdir(parents=True, exist_ok=True)
run = lambda *a: subprocess.run([str(x) for x in a], check=True)
run("git", "-C", code, "pull", "-q", "--ff-only") if code.exists() else run("git", "clone", "-q", REPO, code)
if not py.exists():
    run(sys.executable, "-m", "venv", HOME / "venv")
run(py, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", code / "requirements.txt")
(HOME / "data").mkdir(exist_ok=True)
(HOME / "data/requirements.done").write_bytes((code / "requirements.txt").read_bytes())
q = lambda p: "'" + str(p).replace("'", "''") + "'"
run("powershell", "-NoProfile", "-Command", f"""$s = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'Leadgen.lnk'))
$s.TargetPath = {q(HOME / 'venv/Scripts/pythonw.exe')}; $s.Arguments = '"' + {q(code / 'desktop/launcher.py')} + '"'
$s.WorkingDirectory = {q(HOME)}; $s.IconLocation = {q(code / 'app/static/logo.ico')}; $s.Save()""")
print("Готово:", HOME)
