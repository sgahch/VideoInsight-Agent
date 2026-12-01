import sys
import subprocess
import shutil
from pathlib import Path

import pytest

from local_helper import process, core


@pytest.mark.parametrize("level,blocked", [(0x0000, True), (0x1000, True), (0x2000, False), (0x3000, False)])
def test_browser_broker_requires_medium_integrity(monkeypatch, level, blocked):
    monkeypatch.setattr(process, "WINDOWS", True)
    monkeypatch.setattr(process, "current_integrity_level", lambda: level)
    issue = process.browser_launch_issue()
    assert bool(issue) is blocked
    if blocked:
        assert "PowerShell" in issue and "管理员" in issue


def test_non_windows_does_not_query_windows_token(monkeypatch):
    monkeypatch.setattr(process, "WINDOWS", False)
    monkeypatch.setattr(process, "current_integrity_level", lambda: pytest.fail("Windows token queried on Linux"))
    assert process.browser_launch_issue() is None


def test_token_query_failure_is_actionable_and_does_not_expose_exception(monkeypatch):
    def broken(): raise OSError("private native details")
    monkeypatch.setattr(process, "WINDOWS", True)
    monkeypatch.setattr(process, "current_integrity_level", broken)
    issue = process.browser_launch_issue()
    assert "PowerShell" in issue and "private native details" not in issue


def test_low_environment_fails_before_creating_profile_or_process(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "browser_launch_issue", lambda: "请从普通 PowerShell 启动本机服务。")
    browser = core.DedicatedBrowser(tmp_path)
    import threading
    with pytest.raises(core.BrowserEnvironmentError, match="PowerShell"):
        browser.open(threading.Event())
    assert browser.profile is None and browser.process is None
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(sys.platform != "win32", reason="Windows native token")
def test_native_integrity_query_returns_a_valid_rid():
    assert 0 <= process.current_integrity_level() <= 0x5000


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file integrity inheritance")
def test_low_tagged_venv_launcher_downgrades_even_a_medium_parent(tmp_path):
    if process.current_integrity_level() < 0x2000:
        pytest.skip("Requires an ordinary desktop process; no elevation is attempted")
    root = Path(__file__).resolve().parents[1]
    interpreter = tmp_path/"venv"/"Scripts"/"python.exe"
    interpreter.parent.mkdir(parents=True)
    shutil.copy2(sys.executable, interpreter)
    shutil.copy2(Path(sys.prefix)/"pyvenv.cfg", interpreter.parent.parent/"pyvenv.cfg")
    command = [str(interpreter), "-c", "from local_helper.process import current_integrity_level; print(hex(current_integrity_level()))"]
    subprocess.run(["icacls", str(interpreter), "/setintegritylevel", "L"], check=True, capture_output=True)
    low = subprocess.run(command, cwd=root, check=True, capture_output=True, text=True, timeout=10)
    assert low.stdout.strip() == "0x1000"
    subprocess.run(["icacls", str(interpreter), "/setintegritylevel", "M"], check=True, capture_output=True)
    normal = subprocess.run(command, cwd=root, check=True, capture_output=True, text=True, timeout=10)
    assert normal.stdout.strip() == "0x2000"
