"""Comment download formats. Only XLSX generation imports the spreadsheet library."""
from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
import io
import json
import math
import re
import tempfile
from typing import Literal

from starlette.responses import StreamingResponse

ExportFormat = Literal["jsonl", "xlsx", "csv", "json", "txt"]
MEDIA_TYPES = {
    "jsonl": "application/x-ndjson", "json": "application/json", "csv": "text/csv", "txt": "text/plain",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
HEADERS = ("评论ID", "评论层级", "根评论ID", "回复目标ID", "昵称", "评论内容", "点赞数", "发布时间（北京时间）", "回复数", "图片链接")
XLSX_MAX_ROWS = 1_048_576
XLSX_MAX_TEXT = 32_767
XML_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


class _WorkbookResponse(StreamingResponse):
    def __init__(self, *args, buffer, **kwargs):
        super().__init__(*args, **kwargs)
        self.buffer = buffer

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            # A disconnected client can skip the normal response background task.
            self.buffer.close()


def comment_timestamp(value) -> float | None:
    if value in (None, "", 0, "0"):
        return None
    try:
        stamp = float(value)
        if stamp >= 100_000_000_000:
            stamp /= 1000
        return stamp if math.isfinite(stamp) and stamp > 0 else None
    except (ValueError, TypeError):
        try:
            date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError, OSError):
            return None


def readable_time(value):
    timestamp = comment_timestamp(value)
    if timestamp is not None:
        try:
            return datetime.fromtimestamp(timestamp, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")
        except (OSError, OverflowError, ValueError):
            pass
    return str(value) if value is not None else ""


def table_row(row):
    return [row["comment_id"], "子评论" if row.get("root_comment_id") else "一级评论",
            row.get("root_comment_id") or "", row.get("parent_comment_id") or "",
            row.get("author_nickname") or "", row.get("content") or "", row.get("like_count", 0),
            readable_time(row.get("create_time")), row.get("reply_count", 0), "\n".join(row.get("pictures") or [])]


def text_chunks(rows, kind, job):
    if kind == "json":
        yield "[\n"
    elif kind == "csv":
        yield "\ufeff"
        buffer = io.StringIO(newline="")
        writer = csv.writer(buffer)
        writer.writerow(HEADERS)
        yield buffer.getvalue()
    elif kind == "txt":
        yield f"视频：{job['url']}\n任务：{job['id']}\n\n"
    first = True
    for index, row in enumerate(rows, 1):
        if kind == "jsonl":
            yield json.dumps(row, ensure_ascii=False) + "\n"
        elif kind == "json":
            if not first:
                yield ",\n"
            yield "\n".join("  " + line for line in json.dumps(row, ensure_ascii=False, indent=2).splitlines())
        elif kind == "csv":
            values = table_row(row)
            # CSV has no cell types. Prevent untrusted text from becoming a formula.
            values = ["'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value for value in values]
            buffer.seek(0)
            buffer.truncate()
            writer.writerow(values)
            yield buffer.getvalue()
        else:
            values = table_row(row)
            yield f"[{index}] {values[1]} · {values[4] or '观众'} · 赞 {values[6]}\n评论ID：{values[0]}\n"
            if values[2]:
                yield f"根评论ID：{values[2]}\n回复目标ID：{values[3]}\n"
            yield f"发布时间：{values[7] or '未知'}\n回复数：{values[8]}\n{values[5] or '（无文字内容）'}\n"
            if values[9]:
                yield f"图片链接：\n{values[9]}\n"
            yield "\n" + "─" * 40 + "\n\n"
        first = False
    if kind == "json":
        yield "\n]\n"


def xlsx_buffer(rows):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Alignment, Font, PatternFill

    output = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
    workbook = Workbook(write_only=True)
    alignment = Alignment(vertical="top", wrap_text=True)

    def cells(sheet, values, *, header=False):
        result = []
        for value in values:
            if isinstance(value, str):
                value = XML_CONTROLS.sub(lambda match: f"\\u{ord(match[0]):04x}", value)
            cell = WriteOnlyCell(sheet, value=value)
            if isinstance(value, str):
                cell.data_type = "s"  # Long identifiers and '=...' stay literal text.
            cell.alignment = alignment
            if header:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="245C49")
            result.append(cell)
        return result

    def sheet(name, headers, widths):
        from openpyxl.utils import get_column_letter
        page = workbook.create_sheet(name)
        page.freeze_panes = "A2"
        for index, width in enumerate(widths, 1):
            page.column_dimensions[get_column_letter(index)].width = width
        page.append(cells(page, headers, header=True))
        return page

    try:
        page = sheet("评论", HEADERS, (25, 12, 25, 25, 20, 70, 12, 23, 12, 50))
        page_rows, page_index = 1, 1
        overflow = None
        overflow_rows, overflow_index = 1, 1
        for row in rows:
            if page_rows == XLSX_MAX_ROWS:
                page.auto_filter.ref = f"A1:J{page_rows}"
                page_index += 1
                page = sheet(f"评论{page_index}", HEADERS, (25, 12, 25, 25, 20, 70, 12, 23, 12, 50))
                page_rows = 1
            values = table_row(row)
            for index, value in enumerate(values):
                if isinstance(value, str):
                    value = XML_CONTROLS.sub(lambda match: f"\\u{ord(match[0]):04x}", value)
                    values[index] = value
                if not isinstance(value, str) or len(value) <= XLSX_MAX_TEXT:
                    continue
                if overflow is None:
                    overflow = sheet("长文本", ("评论ID", "字段", "分段", "内容"), (25, 20, 12, 100))
                for part, start in enumerate(range(0, len(value), XLSX_MAX_TEXT), 1):
                    if overflow_rows == XLSX_MAX_ROWS:
                        overflow_index += 1
                        overflow = sheet(f"长文本{overflow_index}", ("评论ID", "字段", "分段", "内容"), (25, 20, 12, 100))
                        overflow_rows = 1
                    overflow.append(cells(overflow, (row["comment_id"], HEADERS[index], part, value[start:start + XLSX_MAX_TEXT])))
                    overflow_rows += 1
                values[index] = value[:XLSX_MAX_TEXT - 100] + "\n（完整内容见“长文本”工作表）"
            page.append(cells(page, values))
            page_rows += 1
        page.auto_filter.ref = f"A1:J{page_rows}"
        workbook.save(output)
        output.seek(0)
        return output
    except BaseException:
        output.close()
        raise
    finally:
        workbook.close()


def export_response(job, rows, kind: ExportFormat):
    headers = {"Content-Disposition": f'attachment; filename="comments-{job["id"]}.{kind}"',
               "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if kind != "xlsx":
        return StreamingResponse(text_chunks(rows, kind, job), media_type=MEDIA_TYPES[kind], headers=headers)
    output = xlsx_buffer(rows)
    def chunks():
        try:
            while chunk := output.read(65536):
                yield chunk
        finally:
            output.close()
    return _WorkbookResponse(chunks(), buffer=output, media_type=MEDIA_TYPES[kind], headers=headers)
