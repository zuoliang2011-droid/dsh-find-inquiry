"""Local UI verification only: start a disposable instance and print its token URL."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

APP = Path(__file__).resolve().parent / 'DSH-Find' / 'app'
home = Path(tempfile.mkdtemp(prefix='ui-home-'))
work = Path(tempfile.mkdtemp(prefix='ui-work-'))
(home / 'skills').mkdir(parents=True, exist_ok=True)
shutil.copytree(APP / 'skills', home / 'skills', dirs_exist_ok=True)
(work / '待找图').mkdir(parents=True, exist_ok=True)
env = dict(os.environ,
           DSH_HOME=str(home), DSH_AGENTS_HOME=str(home / 'agents'), DSH_TELEMETRY_DISABLED='1',
           SOURCING_PYTHON=str(APP / 'python/python.exe'), SOURCING_SERVER=str(APP / 'engine/server.py'),
           SOURCING_WORK=str(work), ADBUTILS_ADB_PATH=str(APP / 'pydeps/adbutils/binaries/adb.exe'),
           DSH_PRIMARY_RUNTIME='', DSH_OFFICE_SIDECAR='')
proc = subprocess.Popen([str(APP / 'carrier/deepseek_harness_runtime/runtime/deepseek-harness-sdk-runtime-win-x64.exe'),
                         'web', '--patch', str(APP / 'sourcing.yml'), '--no-open', '--host', '127.0.0.1', '--port', '0'],
                        env=env, cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
url = None
deadline = time.time() + 90
while time.time() < deadline and url is None:
    line = proc.stdout.readline()
    if not line:
        break
    match = re.search(r'http://127\.0\.0\.1:\d+/\?token=\S+', line)
    if match:
        url = match.group(0)
print(url or 'NO_URL', flush=True)
Path(sys.argv[1]).write_text(url or '', encoding='utf-8')
try:
    proc.wait(timeout=180)
finally:
    if proc.poll() is None:
        proc.terminate()
