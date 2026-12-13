"""Start an isolated, loopback-only workspace for browser_workspace_smoke.cjs."""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


def run(root: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from acceptance_comments_browser_server import forbid_external_network, isolated_environment

    isolated_environment(root)
    forbid_external_network()
    import uvicorn
    from app import main
    from app.schemas import AnalysisMode, AnalysisResult, AnalyzeRequest, MediaInfo, TranscriptSegment

    titles = [
        "设计系统中的网格与留白", "如何读懂一份产品数据报告", "从用户访谈到产品决策",
        "设计基础课 06｜如何让动效更自然", "科技播客 第 21 期", "摄影笔记 · 长曝光",
        "讲好故事的三个方法", "一小时学会 SQL", "城市漫步｜东京的建筑与街道",
        "AI 产品设计实战：怎样把访谈中的需求转化为可验证的设计方案",
        "从零搭建个人知识库", "交互设计中的细节与反馈",
    ]
    urls = [
        "https://www.bilibili.com/video/BV12x411c7mD", "https://www.douyin.com/video/123",
        "https://www.xiaohongshu.com/explore/example",
    ]
    texts = [
        "什么是好的设计？", "今天我们从一个用户访谈开始，聊聊如何判断一个功能是否值得做。",
        "整理访谈记录时，先标出用户具体遇到了什么困难。",
    ]
    original = main.app.router.lifespan_context

    @asynccontextmanager
    async def seeded(app):
        # Seed after startup recovery so the queued and running fixtures are not resumed.
        async with original(app):
            for i, title in enumerate(titles):
                url = urls[i % len(urls)]
                task = main.task_store.create(AnalyzeRequest(
                    url=url, label=title, client_id="workspace-preview", use_mock=True,
                ))
                if i == 9:
                    main.task_store.set_failed(task.task_id, "ASR [configuration] 当前转写服务未配置，请切换服务后重试。")
                elif i == 11:
                    main.task_store.set_running(task.task_id)
                elif i != 10:
                    main.task_store.set_succeeded(task.task_id, AnalysisResult(
                        mode=AnalysisMode.summary, transcript="\n".join(texts),
                        output="这次分享从用户访谈出发，介绍如何整理原始材料并验证产品设计。",
                        segments=[TranscriptSegment(start=j * 10, end=j * 10 + 10, text=t)
                                  for j, t in enumerate(texts)],
                        media=MediaInfo(source_url=url, title=title),
                        diagnostics={"transcript_complete": True},
                    ))
            yield

    main.app.router.lifespan_context = seeded
    uvicorn.run(main.app, host="127.0.0.1", port=18762, access_log=False)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="vi-workspace-", ignore_cleanup_errors=True) as folder:
        run(Path(folder))
