import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "dist"
RESOURCES = ROOT / 'scripts/images/app_icon.ico'
ICON = RESOURCES if RESOURCES.is_file() else RESOURCES / "app_icon.ico"
command = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--onefile",
           "--noconsole", "--noupx", "--name", 'RZU_BackupManager',
           "--icon", str(ICON), "--add-data", str(RESOURCES) + ";" + '.',
           "--distpath", str(OUTPUT), "--workpath", str(ROOT / "build"),
           "--specpath", str(ROOT / "build"), *['--hidden-import', 'test_backup_v2'], str(ROOT / 'scripts/rzu_backup_manager.py')]
subprocess.run(command, cwd=ROOT, check=True)
print(OUTPUT / ('RZU_BackupManager' + ".exe"))
