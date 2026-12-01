"""Paths and an offline smoke check for the isolated MediaCrawler runtime."""
from __future__ import annotations

import importlib
import importlib.util
import importlib.metadata
import inspect
import json
import os
import shutil
import sys
from pathlib import Path

from crawler_service.engines import BILIBILI_API_VERSION, configured_bili_engine

PROJECT_ROOT = Path(__file__).resolve().parent.parent
UPSTREAM_REVISION = "8f583999006d5b692272c608440e193ca282e73b"
UPSTREAM_REPOSITORY = "https://github.com/NanmiCoder/MediaCrawler.git"
CLIENTS = {
    "dy": ("douyin", "DouYinClient", ("get_aweme_comments", "get_sub_comments")),
    "ks": ("kuaishou", "KuaiShouClient", ("get_video_comments", "get_video_sub_comments")),
    "bili": ("bilibili", "BilibiliClient", ("get_video_comments", "get_video_level_two_comments")),
    "xhs": ("xhs", "XiaoHongShuClient", ("get_note_comments", "get_note_sub_comments")),
}


def upstream_dir() -> Path:
    default = Path("/opt/MediaCrawler")
    if not default.is_dir():
        default = PROJECT_ROOT / ".vendor" / "MediaCrawler"
    return Path(os.environ.get("MEDIACRAWLER_DIR") or default).expanduser().resolve()


def state_dir() -> Path:
    default = Path("/state") if Path("/state").is_dir() else PROJECT_ROOT / "data" / "comments"
    return Path(os.environ.get("COMMENT_CRAWLER_STATE") or default).expanduser().resolve()


def browser_options() -> dict:
    channel = os.environ.get("COMMENT_CRAWLER_BROWSER_CHANNEL", "").strip()
    if channel not in {"", "chrome", "msedge"}:
        raise ValueError("COMMENT_CRAWLER_BROWSER_CHANNEL must be chrome, msedge or empty.")
    return {"channel": channel} if channel else {}


def runtime_status() -> dict:
    source = upstream_dir()
    result = {
        "engine": "MediaCrawler",
        "expected_revision": UPSTREAM_REVISION,
        "source_installed": (source / "config" / "__init__.py").is_file() and (source / "LICENSE").is_file(),
        "playwright_installed": importlib.util.find_spec("playwright") is not None,
        "node_installed": shutil.which("node") is not None,
    }
    result["bili_engine"] = configured_bili_engine()
    result["engines"] = {
        "mediacrawler": {"ready": all(result[k] for k in ("source_installed", "playwright_installed", "node_installed")),
                         "check": "offline_dependency", "platform_access": "not_checked"},
        "bilibili_api": bilibili_runtime_status(),
    }
    return result


def bilibili_runtime_status() -> dict:
    # Health must remain cheap and must not import the optional library.
    try:
        version = importlib.metadata.version("bilibili-api-python")
    except importlib.metadata.PackageNotFoundError:
        version = None
    httpx_installed = importlib.util.find_spec("httpx") is not None
    cryptography_installed = importlib.util.find_spec("cryptography") is not None
    return {"engine": "bilibili_api", "version": version, "expected_version": BILIBILI_API_VERSION,
            "installed": version is not None, "httpx_installed": httpx_installed,
            "cryptography_installed": cryptography_installed,
            "ready": version == BILIBILI_API_VERSION and httpx_installed and cryptography_installed,
            "check": "offline_dependency", "platform_access": "not_checked"}


def check_bilibili_runtime() -> dict:
    result = bilibili_runtime_status()
    if not result["ready"]:
        result["error"] = "Run python -m crawler_service.manage install --engine bilibili_api --no-config."
        return result
    try:
        importlib.import_module("cryptography.fernet")
        lib = importlib.import_module("bilibili_api")
        required = [(lib.Credential, ("sessdata", "bili_jct", "buvid3", "buvid4", "dedeuserid", "ac_time_value")),
                    (lib.video.Video, ("bvid", "aid", "credential")),
                    (lib.comment.get_comments_lazy, ("oid", "type_", "offset", "order", "credential")),
                    (lib.comment.Comment.get_sub_comments, ("page_index", "page_size"))]
        for method, names in required:
            if not set(names) <= inspect.signature(method).parameters.keys():
                raise ValueError("Incompatible API signature")
        for method in ("set_enable_auto_buvid", "set_enable_bili_ticket", "set_wbi_retry_times"):
            if not callable(getattr(lib.request_settings, method, None)):
                raise ValueError("Missing request safety setting")
        result["interfaces_checked"] = True
        result["license"] = "GPL-3.0-or-later"
    except Exception as exc:
        result.update(ready=False, error=f"Offline interface check failed ({type(exc).__name__}); reinstall the pinned dependencies.")
    return result


def check_runtime(engine: str = "mediacrawler") -> dict:
    if engine == "bilibili_api":
        return check_bilibili_runtime()
    if engine != "mediacrawler":
        raise ValueError("Unknown comment engine")
    result = runtime_status()
    result["ready"] = False
    if not all(result[key] for key in ("source_installed", "playwright_installed", "node_installed")):
        result["error"] = "Run python -m crawler_service.manage install first."
        return result
    original_dir = Path.cwd()
    try:
        source = upstream_dir()
        os.chdir(source)
        sys.path.insert(0, str(source))
        for platform, (module, client_name, methods) in CLIENTS.items():
            importlib.import_module(f"media_platform.{module}.core")
            client = getattr(importlib.import_module(f"media_platform.{module}.client"), client_name)
            for method in methods:
                if not callable(getattr(client, method, None)):
                    raise RuntimeError(f"Incompatible {platform} client: missing {method}")
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, **browser_options())
            browser.close()
        result["ready"] = True
        result["clients_checked"] = list(CLIENTS)
        result["chromium_started"] = True
        result["browser"] = os.environ.get("COMMENT_CRAWLER_BROWSER_CHANNEL") or "chromium"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        os.chdir(original_dir)
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=["mediacrawler", "bilibili_api"], default="mediacrawler")
    report = check_runtime(parser.parse_args().engine)
    print(json.dumps(report, ensure_ascii=True))
    raise SystemExit(0 if report["ready"] else 1)
