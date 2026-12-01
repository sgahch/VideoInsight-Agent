"""Engine policy without importing either crawler dependency."""
from __future__ import annotations

import os

ENGINES = {"mediacrawler", "bilibili_api"}
BILIBILI_API_VERSION = "17.4.2"
WORKER_STATES = ("queued", "running")


def configured_bili_engine() -> str:
    engine = os.environ.get("COMMENT_CRAWLER_BILI_ENGINE", "mediacrawler")
    if engine not in ENGINES:
        raise ValueError("COMMENT_CRAWLER_BILI_ENGINE 必须为 mediacrawler 或 bilibili_api。")
    return engine


def engine_for_platform(platform: str) -> str:
    engine = configured_bili_engine()
    return engine if platform == "bili" else "mediacrawler"
