"""Running in the background from login on, by macOS's launchd. `paperfeed autostart` sets it up.

launchd reads what to run from a file in ~/Library/LaunchAgents, and starts the app again if it crashes.
"""
import json
import os
import plistlib
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from paperfeed import db

LABEL = "local.paperfeed"
PASSED_ON = ["HF_HOME", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy"]
PATIENCE = 90               # seconds to wait for the app to answer


def agent_file():
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def log_file():
    return db.data_dir() / "paperfeed.log"


def is_running(port):
    """Whether paperfeed, and not another program, answers at this port."""
    try:
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with direct.open(f"http://127.0.0.1:{port}/status", timeout=5) as response:
            return "scanned" in json.load(response)
    except (OSError, ValueError):
        return False


def launchctl(*words):
    return subprocess.run(["launchctl", *words], capture_output=True, text=True)


def service():
    return f"gui/{os.getuid()}/{LABEL}"


def is_on():
    return sys.platform == "darwin" and launchctl("print", service()).returncode == 0


def description(port):
    """What launchd needs to know."""
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "paperfeed", "--no-browser", "--port", str(port)],
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "ProcessType": "Interactive",                   # otherwise macOS slows it down, and ranking with it
        "WorkingDirectory": str(db.data_dir()),         # not one with a folder called paperfeed, which Python would import
        "StandardOutPath": str(log_file()),
        "StandardErrorPath": str(log_file()),
        "EnvironmentVariables": {"PAPERFEED_DATA": str(db.data_dir()), "PYTHONUNBUFFERED": "1",
                                 **{name: os.environ[name] for name in PASSED_ON if name in os.environ}},
    }


def turn_on(port):
    if sys.platform != "darwin":
        sys.exit("Automatic start is only available on macOS.")
    if not is_on() and is_running(port):
        sys.exit("paperfeed is running in a terminal. Stop it there with Ctrl+C, then run this again.")
    agent_file().parent.mkdir(parents=True, exist_ok=True)
    agent_file().write_bytes(plistlib.dumps(description(port)))
    launchctl("bootout", service())
    launchctl("enable", service())
    for attempt in range(20):               # refused for a moment after bootout, while the old one stops
        result = launchctl("bootstrap", f"gui/{os.getuid()}", str(agent_file()))
        if result.returncode == 0:
            break
        time.sleep(0.5)
    else:
        sys.exit(f"macOS did not accept it: {result.stderr.strip()}")
    wait_for(port)


def turn_off():
    if sys.platform != "darwin":
        sys.exit("Automatic start is only available on macOS.")
    launchctl("bootout", service())
    agent_file().unlink(missing_ok=True)


def restart():
    """Returns the port."""
    if not is_on():
        sys.exit("paperfeed does not run in the background. Turn that on with: paperfeed autostart")
    words = plistlib.loads(agent_file().read_bytes())["ProgramArguments"]
    port = int(words[words.index("--port") + 1])
    result = launchctl("kickstart", "-k", service())
    if result.returncode:
        sys.exit(f"macOS could not restart it: {result.stderr.strip()}")
    time.sleep(1)
    wait_for(port)
    return port


def wait_for(port):
    end = time.monotonic() + PATIENCE
    while not is_running(port):
        if time.monotonic() > end:
            sys.exit(f"paperfeed did not start. The reason should be at the end of {log_file()}")
        time.sleep(0.5)
