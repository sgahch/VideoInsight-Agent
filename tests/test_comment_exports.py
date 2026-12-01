import csv
import io
import json

import pytest
from openpyxl import load_workbook

from tests.test_comment_service import service


TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv", "txt": "text/plain", "json": "application/json", "jsonl": "application/x-ndjson",
}


def read_rows(response, kind):
    if kind == "xlsx":
        workbook = load_workbook(io.BytesIO(response.content))
        sheet = workbook["评论"]
        values = list(sheet.values)
        return [dict(zip(values[0], row)) for row in values[1:]]
    if kind == "csv":
        return list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    if kind == "json":
        return response.json()
    if kind == "jsonl":
        return [json.loads(line) for line in response.text.splitlines()]
    return response.text


@pytest.mark.parametrize("kind", list(TYPES))
def test_export_formats_preserve_unicode_quotes_reply_relations_and_images(service, kind):
    client, api, _ = service
    job = api.store.create("alice", "https://v.douyin.com/test/")
    root_id = "900719925474099312345"
    content = '中文评论，含逗号, "引号"\n第二行😀'
    api.store.save(job["id"], [
        {"comment_id": root_id, "content": content, "author_nickname": "=1+1", "like_count": 12,
         "create_time": 1700000000, "pictures": ["https://example.invalid/图.png"]},
        {"comment_id": "reply", "root_comment_id": root_id, "parent_comment_id": root_id,
         "content": "=HYPERLINK(\"https://example.invalid\")", "like_count": 3},
    ])
    response = client.get(f"/jobs/{job['id']}/export", params={"owner": "alice", "format": kind})
    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == TYPES[kind]
    assert response.headers["content-disposition"].endswith(f'.{kind}"')
    rows = read_rows(response, kind)
    if kind in {"json", "jsonl"}:
        assert rows[0]["content"] == content
        assert rows[0]["comment_id"] == root_id
        assert rows[1]["parent_comment_id"] == rows[1]["root_comment_id"] == root_id
        assert rows[0]["pictures"] == ["https://example.invalid/图.png"]
    elif kind == "txt":
        assert content in rows and root_id in rows and "一级评论" in rows and "子评论" in rows
        assert "https://example.invalid/图.png" in rows
    else:
        assert rows[0]["评论ID"] == root_id and rows[0]["评论内容"] == content
        assert rows[1]["根评论ID"] == rows[1]["回复目标ID"] == root_id
        assert "https://example.invalid/图.png" in rows[0]["图片链接"]
        assert rows[0]["发布时间（北京时间）"] == "2023-11-15 06:13:20"
        assert int(rows[0]["点赞数"]) == 12
        if kind == "xlsx":
            workbook = load_workbook(io.BytesIO(response.content))
            cells = list(workbook["评论"].rows)
            headers = {cell.value: cell.column - 1 for cell in cells[0]}
            assert cells[1][headers["评论ID"]].data_type == "s"
            assert cells[1][headers["昵称"]].value == "=1+1"
            assert cells[1][headers["昵称"]].data_type == "s"
            assert cells[2][headers["评论内容"]].data_type == "s"
        else:
            assert response.content.startswith(b"\xef\xbb\xbf")
            assert rows[0]["昵称"] == "'=1+1"
            assert rows[1]["评论内容"].startswith("'=HYPERLINK")


@pytest.mark.parametrize("kind", list(TYPES))
def test_every_format_exports_all_batches_and_keeps_current_filter(service, kind):
    client, api, _ = service
    job = api.store.create("alice", "https://v.douyin.com/test/")
    api.store.save(job["id"], [{"comment_id": str(i), "content": f"第{i}条", "like_count": i} for i in range(503)])
    url = f"/jobs/{job['id']}/export"
    all_rows = read_rows(client.get(url, params={"owner": "alice", "format": kind}), kind)
    filtered = read_rows(client.get(url, params={"owner": "alice", "format": kind, "sort": "likes", "scope": "roots", "top": 10}), kind)
    if kind == "txt":
        assert all_rows.count("评论ID：") == 503
        assert "第502条" in all_rows and filtered.count("评论ID：") == 10
        assert filtered.index("第502条") < filtered.index("第493条")
    else:
        key = "comment_id" if kind in {"json", "jsonl"} else "评论ID"
        assert len(all_rows) == 503 and all_rows[-1][key] == "502"
        assert [row[key] for row in filtered] == [str(i) for i in range(502, 492, -1)]
    assert client.get(url, params={"owner": "bob", "format": kind}).status_code == 404


@pytest.mark.parametrize("kind", list(TYPES))
def test_empty_exports_are_valid_files_and_invalid_formats_are_rejected(service, kind):
    client, api, _ = service
    job = api.store.create("alice", "https://v.douyin.com/test/")
    url = f"/jobs/{job['id']}/export"
    response = client.get(url, params={"owner": "alice", "format": kind})
    assert response.status_code == 200
    rows = read_rows(response, kind)
    assert "评论ID：" not in rows if kind == "txt" else rows == []
    assert client.get(url, params={"owner": "alice", "format": "exe"}).status_code == 422


@pytest.mark.parametrize("text,expected", [("长" * 32768 + "尾部", "长" * 32768 + "尾部"), ("\x00" * 6000, "\\u0000" * 6000)], ids=["long-text", "escaped-controls"])
def test_excel_keeps_overlong_text_in_segments_without_silent_truncation(service, text, expected):
    client, api, _ = service
    job = api.store.create("alice", "https://v.douyin.com/test/")
    api.store.save(job["id"], [{"comment_id": "long", "content": text}])
    response = client.get(f"/jobs/{job['id']}/export", params={"owner": "alice", "format": "xlsx"})
    assert response.headers["content-type"] == TYPES["xlsx"]
    workbook = load_workbook(io.BytesIO(response.content))
    parts = list(workbook["长文本"].values)[1:]
    assert all(row[:2] == ("long", "评论内容") for row in parts)
    assert "".join(row[3] for row in parts) == expected


def test_excel_download_closes_its_temporary_buffer_and_rolls_over_large_sheets(service, monkeypatch):
    from crawler_service import exports
    client, api, _ = service
    job = api.store.create("alice", "https://v.douyin.com/test/")
    api.store.save(job["id"], [{"comment_id": str(i), "content": "评论\x00内容"} for i in range(5)])
    monkeypatch.setattr(exports, "XLSX_MAX_ROWS", 3)
    buffers = []
    original = exports.tempfile.SpooledTemporaryFile
    def temporary(*args, **kwargs):
        buffer = original(*args, **kwargs)
        buffers.append(buffer)
        return buffer
    monkeypatch.setattr(exports.tempfile, "SpooledTemporaryFile", temporary)
    response = client.get(f"/jobs/{job['id']}/export", params={"owner": "alice", "format": "xlsx"})
    workbook = load_workbook(io.BytesIO(response.content))
    assert workbook.sheetnames == ["评论", "评论2", "评论3"]
    assert sum(sheet.max_row - 1 for sheet in workbook) == 5
    assert "\\u0000" in workbook["评论"]["F2"].value
    assert buffers and all(buffer.closed for buffer in buffers)


def test_excel_download_closes_buffer_immediately_if_the_client_disconnects(service, monkeypatch):
    import asyncio
    from starlette.requests import ClientDisconnect
    from crawler_service import exports
    buffers = []
    original = exports.tempfile.SpooledTemporaryFile
    def temporary(*args, **kwargs):
        buffer = original(*args, **kwargs)
        buffers.append(buffer)
        return buffer
    monkeypatch.setattr(exports.tempfile, "SpooledTemporaryFile", temporary)
    response = exports.export_response({"id":"test"}, iter([]), "xlsx")
    async def disconnected(message):
        if message["type"] == "http.response.body":
            raise OSError("Client disconnected")
    async def run():
        with pytest.raises(ClientDisconnect):
            await response({"type":"http", "asgi":{"spec_version":"2.4"}}, None, disconnected)
        assert buffers[0].closed
    asyncio.run(run())
