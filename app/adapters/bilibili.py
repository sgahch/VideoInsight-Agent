from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from http.cookiejar import CookieJar
from urllib.parse import parse_qs, urlparse

import httpx

from app.account_auth import account_owner
from app.errors import WorkflowError
from app.media_urls import canonical_media_url
from app.schemas import MediaInfo, TranscriptSegment
from app.subtitles import MAX_SUBTITLE_BYTES
from app.url_safety import PublicOnlyTransport, UnsafeURL


_VIDEO_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
_SHORT_HOSTS = {"b23.tv", "www.b23.tv", "bili2233.cn", "www.bili2233.cn"}
_BATCH_PAGE_SIZE = 30
_VIDEO_ID = re.compile(r"BV[A-Za-z0-9]{10}|av[0-9]{1,20}")
_SPACE_COLLECTION = re.compile(r"/([1-9][0-9]{0,19})/lists/([1-9][0-9]{0,19})/?")
_SPACE_COLLECTION_LEGACY = re.compile(r"/([1-9][0-9]{0,19})/channel/collectiondetail/?")
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}


class _RiskControlError(WorkflowError):
    pass


def is_bilibili_video_url(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.hostname in _SHORT_HOSTS or (
        parsed.hostname in _VIDEO_HOSTS and parsed.path.startswith("/video/")
    )


def _cookie_jar(cookie_args: list[str]) -> CookieJar:
    if not cookie_args:
        return CookieJar()
    # 与下载命令共用 yt-dlp 的 cookies 参数解析，兼容 Netscape 文件和浏览器配置。
    # 不进入 YoutubeDL 上下文，不回写共享 cookies；传入的文件也是任务临时副本。
    from yt_dlp import YoutubeDL, parse_options

    try:
        options = parse_options(["--ignore-config", *cookie_args]).ydl_opts
        return YoutubeDL({**options, "quiet": True}).cookiejar
    except Exception as exc:
        raise WorkflowError(
            "读取 B 站 Cookie 失败，请在「平台 Cookies 授权」更新后重试。"
        ) from exc


def _api_get(client: httpx.Client, path: str, params: dict) -> dict | list:
    response = client.get(f"https://api.bilibili.com{path}", params=params)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise WorkflowError("B 站接口返回了无效数据，请稍后重试。")
    code = payload.get("code")
    if code in {-352, -412, -401}:
        raise _RiskControlError(
            "B 站触发了访问风控，请稍后重试，或在「平台 Cookies」上传 B 站登录态；"
            "也可改用「上传文件分析」。"
        )
    if code in {-101, -403, -10403}:
        raise WorkflowError("该 B 站视频需要登录或访问权限，请上传有权限的 B 站 Cookies 后重试。")
    if code in {-404, 62002, 62012}:
        raise WorkflowError("该 B 站视频不存在、已下架或不可见，请确认链接。")
    if code != 0 or not isinstance(payload.get("data"), (dict, list)):
        raise WorkflowError(f"B 站解析失败：{payload.get('message') or '接口未返回视频数据'}（{code}）")
    return payload["data"]


def _video_detail(client: httpx.Client, query: dict) -> dict:
    try:
        detail = _api_get(client, "/x/web-interface/view", query)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 412:
            raise
    except _RiskControlError:
        pass
    else:
        if not isinstance(detail, dict):
            raise WorkflowError("B 站详情接口返回了无效数据，请稍后重试。")
        return detail
    # 部分服务器仅详情接口被风控；分 P 接口仍提供合法的 cid、标题和时长。
    # 不重复请求已被拒绝的接口，也不臆造无法取得的 UP 主信息。
    pages = _api_get(client, "/x/player/pagelist", query)
    if not isinstance(pages, list) or not pages:
        raise WorkflowError("B 站未返回视频分 P 信息，请确认链接或上传 B 站 Cookies 后重试。")
    return {"bvid": query.get("bvid"), "pages": pages}


def _media_urls(stream: dict, primary_keys: tuple[str, ...]) -> list[str]:
    primary = next((stream.get(key) for key in primary_keys if stream.get(key)), None)
    backups = stream.get("backupUrl") or stream.get("backup_url") or []
    if not isinstance(backups, list):
        backups = []
    return list(dict.fromkeys(
        url for url in [primary, *backups]
        if isinstance(url, str) and urlparse(url).scheme in {"http", "https"}
    ))


def _formats(play_info: dict) -> list[dict]:
    formats = []
    dash = play_info.get("dash") or {}
    for kind in ("audio", "video"):
        for stream in dash.get(kind) or []:
            for index, url in enumerate(_media_urls(stream, ("baseUrl", "base_url"))):
                formats.append({
                    "format_id": f"{kind}-{stream.get('id')}-{stream.get('codecid', 0)}-cdn{index}",
                    "source_preference": -index,
                    "url": url,
                    "ext": "m4a" if kind == "audio" else "mp4",
                    "acodec": stream.get("codecs") if kind == "audio" else "none",
                    "vcodec": "none" if kind == "audio" else stream.get("codecs"),
                    "tbr": (stream.get("bandwidth") or 0) / 1000,
                    "width": stream.get("width"),
                    "height": stream.get("height"),
                })
    # 老视频可能仅返回分段的音视频合流，必须保留全部分段，避免静默截短。
    parts = [(part, _media_urls(part, ("url",))) for part in play_info.get("durl") or []]
    if parts and all(urls for _, urls in parts):
        for index in range(max(len(urls) for _, urls in parts)):
            fragments = [
                {"url": urls[index] if index < len(urls) else urls[0],
                 "duration": (part.get("length") or 0) / 1000}
                for part, urls in parts
            ]
            formats.append({
                "format_id": f"http-cdn{index}",
                "source_preference": -index,
                "url": fragments[0]["url"],
                "ext": "mp4",
                **({"fragments": fragments, "protocol": "http_dash_segments"} if len(fragments) > 1 else {}),
            })
    return formats


def _video_page(client: httpx.Client, url: str) -> tuple[dict, str, int, dict, dict]:
    for _ in range(5):
        if urlparse(url).hostname not in _SHORT_HOSTS:
            break
        response = client.get(url, follow_redirects=False)
        if not response.is_redirect or "location" not in response.headers:
            response.raise_for_status()
            raise WorkflowError("无法展开 B 站短链接，请粘贴包含 BV/av 号的视频链接。")
        url = str(response.url.join(response.headers["location"]))
    parsed = urlparse(url)
    if parsed.hostname not in _VIDEO_HOSTS or not parsed.path.startswith("/video/"):
        raise WorkflowError("该 B 站链接未指向单个视频，请粘贴包含 BV/av 号的视频链接。")
    video_id = parsed.path.split("/")[2]
    if video_id.startswith("BV") and video_id[2:].isalnum():
        query = {"bvid": video_id}
    elif video_id.startswith("av") and video_id[2:].isdigit():
        query = {"aid": video_id[2:]}
    else:
        raise WorkflowError("无法识别 B 站视频编号，请检查链接中的 BV/av 号。")
    try:
        page_number = int(parse_qs(parsed.query).get("p", ["1"])[0])
    except ValueError as exc:
        raise WorkflowError("B 站分 P 参数无效，请检查链接中的 p 参数。") from exc
    detail = _video_detail(client, query)
    pages = detail.get("pages") or [{"page": 1, "cid": detail.get("cid")}]
    page = next((item for item in pages if isinstance(item, dict) and item.get("page") == page_number), None)
    if page is None or not page.get("cid"):
        raise WorkflowError("找不到链接指定的 B 站分 P，请检查链接中的 p 参数。")
    return query, video_id, page_number, detail, page


def _space_collection(url: str) -> tuple[str, str] | None:
    parsed = urlparse(url)
    if parsed.hostname != "space.bilibili.com":
        return None
    error = "请粘贴 B 站视频链接或 UP 主空间里的合集链接。"
    if parsed.scheme not in {"https", "http"} or "@" in parsed.netloc or parsed.port not in {None, 80, 443}:
        raise WorkflowError(error)
    query = parse_qs(parsed.query, max_num_fields=100, keep_blank_values=True)
    match = _SPACE_COLLECTION.fullmatch(parsed.path)
    if match and query.get("type", ["season"]) == ["season"]:
        return match[1], match[2]
    legacy = _SPACE_COLLECTION_LEGACY.fullmatch(parsed.path)
    ids = query.get("sid", [])
    if legacy and len(ids) == 1 and re.fullmatch(r"[1-9][0-9]{0,19}", ids[0]):
        return legacy[1], ids[0]
    raise WorkflowError(error)


def _batch_item(video_id: str, title: str | None, duration: int | float | None, part: int | None = None) -> dict:
    url = f"https://www.bilibili.com/video/{video_id}"
    if type(part) is int and 1 <= part <= 99999:
        url += f"?p={part}"
    return {
        "url": url, "title": title.strip()[:300] if isinstance(title, str) and title.strip() else video_id,
        "duration": duration if type(duration) in (int, float) and 0 < duration <= 1_000_000 else None,
        "part": part,
    }


def _archive_items(archives: list[dict]) -> list[dict]:
    items = {}
    for archive in archives:
        if not isinstance(archive, dict):
            continue
        details = archive.get("arc") if isinstance(archive.get("arc"), dict) else archive
        identifier = ""
        for info in (archive, details):
            bvid, aid = info.get("bvid"), info.get("aid")
            if isinstance(bvid, str) and _VIDEO_ID.fullmatch(bvid):
                identifier = bvid
                break
            if type(aid) is int and 0 < aid < 10**20:
                identifier = f"av{aid}"
        if not identifier:
            continue
        part = archive.get("page")
        number = part.get("page") if isinstance(part, dict) else None
        number = number if type(number) is int and 1 <= number <= 99999 else None
        item = _batch_item(identifier, archive.get("title") or details.get("title"), details.get("duration"), number)
        items.setdefault(item["url"], item)
    return list(items.values())


def _batch_page(items: list[dict], *, kind: str, title: str, page: int, total: int, has_collection: bool) -> dict:
    return {"kind": kind, "title": title, "page": page, "total": total, "items": items,
            "has_collection": has_collection, "has_more": page * _BATCH_PAGE_SIZE < total}


def preview_bilibili_batch(url: str, cookie_args: list[str], *, page: int = 1, kind: str = "parts") -> dict:
    """Preview individual videos from a Bilibili multipart upload or creator collection."""
    space = _space_collection(url)
    if not space and not is_bilibili_video_url(url):
        raise WorkflowError("请粘贴 B 站视频链接或 UP 主空间里的合集链接。")
    with httpx.Client(headers=_HEADERS, cookies=_cookie_jar(cookie_args), timeout=10, trust_env=False,
                      transport=PublicOnlyTransport()) as client:
        if space:
            mid, season_id = space
            client.headers["Referer"] = f"https://space.bilibili.com/{mid}/"
            result = _api_get(client, "/x/polymer/web-space/seasons_archives_list", {
                "mid": mid, "season_id": season_id, "page_num": page, "page_size": _BATCH_PAGE_SIZE,
            })
            if not isinstance(result, dict) or not isinstance(result.get("archives"), list):
                raise WorkflowError("B 站未返回合集视频，请检查链接或平台授权。")
            meta, pagination = result.get("meta") or {}, result.get("page") or {}
            items = _archive_items(result["archives"])
            count = pagination.get("total")
            return _batch_page(items, kind="collection", title=meta.get("name") or "B 站合集", page=page,
                               total=count if type(count) is int and count >= 0 else len(items), has_collection=False)

        canonical = canonical_media_url(url, resolve_short=True)
        # Preview all parts even when the link selects one of them.
        _, identifier, _, detail, _ = _video_page(client, canonical.split("?", 1)[0])
        season = detail.get("ugc_season") or {}
        episodes = [episode for section in season.get("sections") or [] if isinstance(section, dict)
                    for episode in section.get("episodes") or []]
        if kind == "collection":
            items = _archive_items(episodes)
            if not items:
                raise WorkflowError("这个视频未提供可读取的合集。可直接粘贴 UP 主空间中的合集链接。")
            title = season.get("title") or "B 站合集"
        else:
            video_id = detail.get("bvid") or identifier
            if not isinstance(video_id, str) or not _VIDEO_ID.fullmatch(video_id):
                video_id = identifier
            pages = detail.get("pages") or [{"page": 1, "cid": detail.get("cid"), "duration": detail.get("duration")}]
            items = [_batch_item(video_id, item.get("part") or detail.get("title"), item.get("duration"), item["page"])
                     for item in pages if isinstance(item, dict) and item.get("cid") and type(item.get("page")) is int]
            title = detail.get("title") or f"{video_id} 分 P"
    start = (page - 1) * _BATCH_PAGE_SIZE
    return _batch_page(items[start:start + _BATCH_PAGE_SIZE], kind=kind, title=title, page=page,
                       total=len(items), has_collection=bool(episodes))


@dataclass(frozen=True)
class BilibiliSubtitle:
    media: MediaInfo
    segments: list[TranscriptSegment]
    language: str


# Track discovery and cue mapping adapted from JefferyHcool/BiliNote (MIT).
# See THIRD_PARTY_NOTICES.md.
def _track_order(track: dict) -> tuple[bool, bool]:
    language = str(track.get("lan") or "").lower()
    return bool(track.get("ai_type")) or language.startswith("ai-"), not language.removeprefix("ai-").startswith("zh")


def _read_subtitle_track(client: httpx.Client, raw_url: str) -> list[TranscriptSegment]:
    url = "https:" + raw_url if raw_url.startswith("//") else raw_url
    parsed = urlparse(url)
    host = parsed.hostname or ""
    if (
        parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in {None, 443}
        or not any(host == domain or host.endswith("." + domain) for domain in ("hdslb.com", "bilibili.com"))
    ):
        return []
    with client.stream("GET", url, follow_redirects=False) as response:
        response.raise_for_status()
        raw = bytearray()
        for chunk in response.iter_bytes():
            if len(raw) + len(chunk) > MAX_SUBTITLE_BYTES:
                return []
            raw.extend(chunk)
    payload = json.loads(raw)
    body = payload.get("body") if isinstance(payload, dict) else None
    if not isinstance(body, list):
        return []
    segments = []
    for item in body:
        if not isinstance(item, dict):
            continue
        text, start, end = item.get("content"), item.get("from"), item.get("to")
        if (
            isinstance(text, str) and text.strip()
            and type(start) in (int, float) and type(end) in (int, float)
            and 0 <= start < end <= 1_000_000
        ):
            segments.append(TranscriptSegment(start=start, end=end, text=text.strip()))
    return segments


def resolve_bilibili_subtitle(url: str, cookie_args: list[str]) -> BilibiliSubtitle | None:
    """Read captions for the requested part, or let the audio workflow continue."""
    try:
        if account_owner():
            url = canonical_media_url(url, resolve_short=True)
        with httpx.Client(headers=_HEADERS, cookies=_cookie_jar(cookie_args), timeout=7, trust_env=False,
                          **({"transport": PublicOnlyTransport()} if account_owner() else {})) as client:
            query, video_id, number, detail, page = _video_page(client, url)
            params = {**query, "cid": page["cid"]}
            if detail.get("aid"):
                params["aid"] = detail["aid"]
            data = _api_get(client, "/x/player/wbi/v2", params)
        container = data.get("subtitle") if isinstance(data, dict) else None
        tracks = container.get("subtitles") if isinstance(container, dict) else None
        if not isinstance(tracks, list):
            return None
        available = sorted(
            [track for track in tracks if isinstance(track, dict) and isinstance(track.get("subtitle_url"), str)],
            key=_track_order,
        )
        if not available:
            return None
        # The CDN URL authorizes the download. Keep platform cookies on the API origin.
        with httpx.Client(headers=_HEADERS, timeout=7, trust_env=False, transport=PublicOnlyTransport()) as client:
            for track in available[:3]:
                try:
                    segments = _read_subtitle_track(client, track["subtitle_url"])
                except (httpx.HTTPError, UnsafeURL, ValueError):
                    continue
                if segments:
                    bvid = detail.get("bvid") or video_id
                    title = page.get("part") if len(detail.get("pages") or []) > 1 else detail.get("title")
                    author = detail.get("owner")
                    duration = page.get("duration") or detail.get("duration")
                    media = MediaInfo(
                        title=title or page.get("part") or bvid,
                        author=author.get("name") if isinstance(author, dict) else None,
                        duration=duration if type(duration) in (int, float) and math.isfinite(duration) else None,
                        source_url=f"https://www.bilibili.com/video/{bvid}?p={number}",
                        source_kind="bilibili_subtitle",
                    )
                    return BilibiliSubtitle(media, segments, str(track.get("lan") or "")[:32])
    except (WorkflowError, httpx.HTTPError, UnsafeURL, ValueError, TypeError, AttributeError):
        return None
    return None


def resolve_bilibili_info(url: str, cookie_args: list[str]) -> dict:
    """通过详情和播放接口生成 yt-dlp 输入，避免请求易被 412 拦截的视频 HTML。"""
    try:
        if account_owner():
            url = canonical_media_url(url, resolve_short=True)
        with httpx.Client(
            headers=_HEADERS, cookies=_cookie_jar(cookie_args), timeout=20, trust_env=False,
            **({"transport": PublicOnlyTransport()} if account_owner() else {}),
        ) as client:
            query, video_id, page_number, detail, page = _video_page(client, url)
            play_info = _api_get(client, "/x/player/playurl", {
                **query, "cid": page["cid"], "fnval": 16, "qn": 64, "fourk": 1,
            })
            if not isinstance(play_info, dict):
                raise WorkflowError("B 站播放接口返回了无效数据，请稍后重试。")
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in {403, 412, 429}:
            raise WorkflowError(
                "B 站拒绝了当前请求（访问风控），请稍后重试或上传 B 站 Cookies；"
                "也可改用「上传文件分析」。"
            ) from exc
        raise WorkflowError(f"B 站接口请求失败（HTTP {exc.response.status_code}），请稍后重试。") from exc
    except httpx.HTTPError as exc:
        raise WorkflowError("无法连接 B 站接口，请检查网络后重试。") from exc
    except UnsafeURL as exc:
        raise WorkflowError(f"B 站链接无法安全解析：{exc}") from exc
    except ValueError as exc:
        raise WorkflowError("B 站接口未返回有效 JSON，请稍后重试。") from exc

    formats = _formats(play_info)
    if not formats:
        raise WorkflowError("B 站未返回可用音视频流，请确认视频可播放，或上传 B 站 Cookies 后重试。")
    bvid = detail.get("bvid") or video_id
    pages = detail.get("pages") or [page]
    return {
        "id": f"{bvid}_{page['cid']}",
        "title": (page.get("part") if len(pages) > 1 else detail.get("title")) or page.get("part") or bvid,
        "uploader": (detail.get("owner") or {}).get("name"),
        "duration": page.get("duration") or play_info.get("timelength", 0) / 1000 or detail.get("duration"),
        "webpage_url": f"https://www.bilibili.com/video/{bvid}?p={page_number}",
        "extractor": "bilibili_api",
        "http_headers": _HEADERS.copy(),
        "formats": formats,
    }
