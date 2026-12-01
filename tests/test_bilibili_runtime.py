"""Offline engine health and management contracts."""
import importlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from crawler_service import manage, runtime


def test_minimal_bilibili_requirements_allow_service_imports(tmp_path):
    """Model an install without packages omitted from the minimal requirements."""
    from packaging.requirements import Requirement

    def declared(path):
        names = set()
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("-r "):
                names.update(declared(path.parent / line[3:].strip()))
            else:
                names.add(Requirement(line).name.lower())
        return names

    requirements = declared(runtime.PROJECT_ROOT / "crawler_service/requirements-bilibili.txt")
    code = """
import importlib.abc, os, sys
class MinimalInstall(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if os.environ['TEST_CRYPTOGRAPHY_DECLARED'] != '1' and fullname.split('.')[0] == 'cryptography':
            raise ModuleNotFoundError("No module named 'cryptography'", name=fullname)
sys.meta_path.insert(0, MinimalInstall())
import crawler_service.api
import crawler_service.worker
print('comment service imports succeeded')
"""
    result = subprocess.run([sys.executable, "-B", "-c", code], cwd=runtime.PROJECT_ROOT,
                            env={**os.environ, "COMMENT_CRAWLER_STATE": str(tmp_path / "state"),
                                 "PYTHON_DOTENV_DISABLED": "1",
                                 "TEST_CRYPTOGRAPHY_DECLARED": str(int("cryptography" in requirements))},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "comment service imports succeeded" in result.stdout


def test_bilibili_health_rejects_missing_service_crypto_dependency(monkeypatch):
    original = runtime.importlib.util.find_spec
    monkeypatch.setattr(runtime.importlib.util, "find_spec",
                        lambda name: None if name == "cryptography" else original(name))
    monkeypatch.setattr(runtime.importlib.metadata, "version", lambda name: "17.4.2")
    report = runtime.bilibili_runtime_status()
    assert report["ready"] is False
    assert report["cryptography_installed"] is False


def test_health_preserves_legacy_fields_and_distinguishes_platform_access(monkeypatch):
    monkeypatch.setenv("COMMENT_CRAWLER_BILI_ENGINE", "bilibili_api")
    report = runtime.runtime_status()
    assert report["engine"] == "MediaCrawler"
    assert {"source_installed", "node_installed", "playwright_installed"} <= report.keys()
    assert report["bili_engine"] == "bilibili_api"
    engine = report["engines"]["bilibili_api"]
    assert engine["platform_access"] == "not_checked"
    assert engine["check"] == "offline_dependency"


def test_default_health_never_imports_optional_library(monkeypatch):
    monkeypatch.delenv("COMMENT_CRAWLER_BILI_ENGINE", raising=False)
    original = importlib.import_module
    def guarded(name, *args, **kwargs):
        assert name != "bilibili_api"
        return original(name, *args, **kwargs)
    monkeypatch.setattr(importlib, "import_module", guarded)
    assert runtime.runtime_status()["bili_engine"] == "mediacrawler"


def test_invalid_switch_is_explicitly_rejected(monkeypatch):
    monkeypatch.setenv("COMMENT_CRAWLER_BILI_ENGINE", "typo")
    with pytest.raises(ValueError, match="COMMENT_CRAWLER_BILI_ENGINE"):
        runtime.runtime_status()


def test_new_engine_check_does_not_require_legacy_source_or_browser(monkeypatch, tmp_path):
    monkeypatch.setenv("MEDIACRAWLER_DIR", str(tmp_path / "missing"))
    report = runtime.check_runtime(engine="bilibili_api")
    assert report["engine"] == "bilibili_api"
    assert report["platform_access"] == "not_checked"
    if importlib.util.find_spec("bilibili_api"):
        assert report["ready"] is True
        assert report["version"] == "17.4.2"
        assert report["interfaces_checked"] is True
    else:
        assert report["ready"] is False
        assert "install" in report["error"]


def test_bili_only_install_does_not_clone_or_download_browser_or_modify_config(monkeypatch, tmp_path):
    monkeypatch.setattr(manage, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(manage.shutil, "which", lambda name: "/tools/uv" if name == "uv" else None)
    calls = []
    monkeypatch.setattr(manage, "run_command", lambda command, **kw: calls.append(command))
    python = tmp_path / ".venv-comments" / "python"
    monkeypatch.setattr(manage, "runtime_python", lambda: python)
    monkeypatch.setattr(manage, "configure_local", lambda *a, **kw: pytest.fail("--no-config must not modify .env"))
    manage.install(8090, configure=False, engine="bilibili_api")
    assert any("3.12" in command for command in calls)
    assert any("install" in command and any("requirements-bilibili.txt" in str(arg) for arg in command) for command in calls)
    assert not any("clone" in command or "playwright" in command for command in calls)
    assert calls[-1][-2:] == ["--engine", "bilibili_api"]


def test_local_driver_repair_isolates_shared_cache_before_changing_file_label(monkeypatch, tmp_path):
    import os
    root = tmp_path / "project"
    node = root / ".venv-comments/Lib/site-packages/playwright/driver/node.exe"
    node.parent.mkdir(parents=True)
    cache = tmp_path / "cached-node.exe"
    cache.write_bytes(b"synthetic driver executable")
    os.link(cache, node)
    monkeypatch.setattr(manage, "PROJECT_ROOT", root)
    monkeypatch.setattr(manage.sys, "platform", "win32")
    # Only the Windows metadata tool is replaced; the hard-link isolation is real.
    monkeypatch.setattr(manage.subprocess, "run", lambda *a, **kw: None)
    manage.prepare_local_browser_runtime(root / ".venv-comments/Scripts/python.exe")
    assert not os.path.samefile(cache, node)
    assert node.read_bytes() == b"synthetic driver executable"
    assert cache.read_bytes() == b"synthetic driver executable"
    assert node.stat().st_nlink == 1


def test_local_driver_repair_refuses_a_runtime_outside_the_project(monkeypatch, tmp_path):
    node = tmp_path / "external/Lib/site-packages/playwright/driver/node.exe"
    node.parent.mkdir(parents=True)
    node.write_bytes(b"external driver")
    monkeypatch.setattr(manage, "PROJECT_ROOT", tmp_path / "project")
    monkeypatch.setattr(manage.sys, "platform", "win32")
    monkeypatch.setattr(manage.subprocess, "run", lambda *a, **kw: pytest.fail("An external file must not be relabeled"))
    with pytest.raises(RuntimeError, match="outside"):
        manage.prepare_local_browser_runtime(tmp_path / "external/Scripts/python.exe")
    assert node.read_bytes() == b"external driver"
