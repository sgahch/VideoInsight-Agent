"""Search persisted task results under the same ownership rules as the library."""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from pathlib import Path


_SEARCH = """
WITH owned AS MATERIALIZED (
    SELECT task_id, created_at, result_json,
           COALESCE(NULLIF(json_extract(result_json, '$.title'), ''),
                    NULLIF(json_extract(result_json, '$.media.title'), ''), '未命名视频') AS title,
           COALESCE(json_extract(result_json, '$.diagnostics.asr_timestamps'), 1) AS timed,
           json_extract(result_json, '$.diagnostics.legacy_study_transcript') AS legacy
    FROM tasks
    WHERE client_id IS :owner AND status = 'succeeded' AND json_valid(result_json)
), excerpts AS (
    SELECT o.task_id, o.title, o.created_at, o.timed, i.key AS cue,
           json_extract(i.value, '$.start') AS start,
           json_extract(i.value, '$.end') AS end,
           json_extract(i.value, '$.text') AS body
    FROM owned o
    JOIN json_each(CASE WHEN json_array_length(o.result_json, '$.segments') > 0
        THEN json_extract(o.result_json, '$.segments')
        ELSE json_array(json_object('text', json_extract(o.result_json, '$.transcript'))) END) i
    WHERE i.type = 'object'
), found AS MATERIALIZED (
    SELECT *, instr(lower(body), lower(:query)) AS position FROM excerpts
    WHERE typeof(body) = 'text'
), matches AS (
    SELECT * FROM found WHERE position > 0
    UNION ALL
    SELECT o.task_id, o.title, o.created_at, 0, NULL, NULL, NULL,
           json_extract(o.result_json, '$.transcript'),
           instr(lower(json_extract(o.result_json, '$.transcript')), lower(:query))
    FROM owned o
    WHERE o.legacy AND NOT EXISTS (
        SELECT 1 FROM found f WHERE f.task_id = o.task_id AND f.position > 0
    )
)
SELECT task_id, title, timed, cue, start, end,
       substr(body, max(1, position - 75), 150 + length(:query)) AS excerpt
FROM matches WHERE position > 0
ORDER BY created_at DESC, task_id DESC, cue ASC LIMIT :limit OFFSET :offset
"""


def search_transcripts(db_path: Path, owner: str | None, query: str, offset: int, limit: int) -> dict:
    with closing(sqlite3.connect(db_path, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(_SEARCH, {
            "owner": owner, "query": query, "offset": offset, "limit": limit + 1,
        }).fetchall()
    items = []
    for row in rows[:limit]:
        start, end = row["start"], row["end"]
        timed = (row["timed"] and isinstance(start, (int, float)) and isinstance(end, (int, float))
                 and math.isfinite(start) and math.isfinite(end) and 0 <= start < end)
        items.append({"task_id": row["task_id"], "title": row["title"], "excerpt": row["excerpt"],
                      "start": start if timed else None, "end": end if timed else None,
                      "paragraph": row["cue"] if timed else None})
    return {"items": items, "next_offset": offset + limit if len(rows) > limit else None}
