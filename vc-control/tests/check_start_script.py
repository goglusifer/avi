"""Runs the start script of this system twice: the second start must find the data of the first.

It uses a temporary data folder. `--default-folder` uses the real one of this user, for test machines only.
"""

import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path

FOLDER = Path(__file__).parent.parent
URL = "http://127.0.0.1:8443"
LOGIN = {"username": "admin", "password": "start-script-check"}


def wait_for_app(process: subprocess.Popen, running: bool) -> None:
    for _ in range(180):
        try:
            answers = urllib.request.urlopen(f"{URL}/health", timeout=2).read() == b"vccontrol"
        except OSError:
            answers = False
        if answers == running:
            return
        if running and process.poll() is not None:
            sys.exit(f"The start script ended early with code {process.returncode}.")
        time.sleep(1)
    sys.exit(f"The app did not {'start' if running else 'stop'}.")


def run_once(environment: dict[str, str]) -> None:
    script = ["cmd", "/c", "start-windows.cmd"] if sys.platform == "win32" else ["./start.sh"]
    process = subprocess.Popen(script, cwd=FOLDER, env=environment, stdin=subprocess.DEVNULL)
    wait_for_app(process, True)
    browser = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))
    page = browser.open(f"{URL}/login", urllib.parse.urlencode(LOGIN).encode()).read().decode()
    token = re.search(r'name="csrf" value="([^"]+)"', page).group(1)
    browser.open(f"{URL}/stop", urllib.parse.urlencode({"csrf": token}).encode())
    wait_for_app(process, False)
    if code := process.wait(30):
        sys.exit(f"The start script ended with code {code}.")


try:
    urllib.request.urlopen(f"{URL}/health", timeout=2)
except OSError:
    pass
else:
    sys.exit("Something already answers on port 8443. Stop it first.")
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
    environment = dict(os.environ)
    if "--default-folder" not in sys.argv:
        environment["VCC_DATA_DIR"] = folder
    run_once(environment | {"VCC_ADMIN_PASSWORD": LOGIN["password"]})
    run_once(environment)
print("Started, stopped and started again with the same login.")
