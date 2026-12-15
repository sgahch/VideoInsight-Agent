"""Owner-scoped project grouping and persisted multi-video chat history."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime
from pathlib import Path
import sqlite3
from threading import RLock
from uuid import uuid4

from app.schemas import AnalysisResult, AnalyzeRequest, TaskRecord, TaskStatus

_SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    project_id      TEXT PRIMARY KEY,
    owner_id        TEXT,
    name            TEXT NOT NULL,
    description     TEXT NOT NULL DEFAULT '',
    chat_generation INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_projects_owner ON projects(owner_id, updated_at);
CREATE TABLE IF NOT EXISTS project_messages (
    message_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(project_id) ON DELETE CASCADE,
    role       TEXT NOT NULL CHECK(role IN ('user', 'assistant')),
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_project_messages_proj ON project_messages(project_id, created_at);
"""

PROJECT_CONTEXT_MAX_CHARS = 180_000


def _require_owner(owner_id: str | None) -> str:
    clean = (owner_id or "").strip()
    if not clean:
        raise PermissionError("缺少有效的用户或客户端身份标识。")
    return clean


def _owner_clause(column: str, owner_id: str | None) -> tuple[str, list[object]]:
    clean = _require_owner(owner_id)
    return f"{column} = ?", [clean]


class ProjectStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._lock = RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _init_schema(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.executescript(_SCHEMA)

    def create(self, owner_id: str | None, name: str, description: str = "") -> dict:
        clean_owner = _require_owner(owner_id)
        clean_name = name.strip()[:80]
        if not clean_name:
            raise ValueError("请输入项目名称。")
        clean_desc = description.strip()[:400]
        project_id = uuid4().hex
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT INTO projects (project_id, owner_id, name, description, chat_generation, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 0, ?, ?)",
                (project_id, clean_owner, clean_name, clean_desc, now, now),
            )
        return {
            "project_id": project_id,
            "name": clean_name,
            "description": clean_desc,
            "chat_generation": 0,
            "created_at": now,
            "updated_at": now,
            "total_tasks": 0,
            "ready_tasks": 0,
        }

    def list_projects(self, owner_id: str | None) -> list[dict]:
        p_clause, p_params = _owner_clause("p.owner_id", owner_id)
        t_clause, t_params = _owner_clause("t.client_id", owner_id)
        sql = f"""
            SELECT p.project_id, p.name, p.description, p.chat_generation, p.created_at, p.updated_at,
                   COUNT(t.task_id) AS total_tasks,
                   SUM(CASE WHEN t.status = 'succeeded' THEN 1 ELSE 0 END) AS ready_tasks
            FROM projects p
            LEFT JOIN tasks t ON t.project_id = p.project_id AND {t_clause}
            WHERE {p_clause}
            GROUP BY p.project_id
            ORDER BY p.updated_at DESC, p.rowid DESC
        """
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(sql, [*t_params, *p_params]).fetchall()
        return [
            {
                "project_id": row["project_id"],
                "name": row["name"],
                "description": row["description"],
                "chat_generation": int(row["chat_generation"] or 0),
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
                "total_tasks": int(row["total_tasks"] or 0),
                "ready_tasks": int(row["ready_tasks"] or 0),
            }
            for row in rows
        ]

    def get(self, project_id: str, owner_id: str | None) -> dict | None:
        clause, params = _owner_clause("owner_id", owner_id)
        with self._lock, closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT project_id, name, description, chat_generation, created_at, updated_at "
                f"FROM projects WHERE project_id = ? AND {clause}",
                [project_id, *params],
            ).fetchone()
        if row is None:
            return None
        return {
            "project_id": row["project_id"],
            "name": row["name"],
            "description": row["description"],
            "chat_generation": int(row["chat_generation"] or 0),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def update(self, project_id: str, owner_id: str | None, *, name: str | None = None, description: str | None = None) -> dict | None:
        fields: list[str] = []
        values: list[object] = []
        if name is not None:
            clean_name = name.strip()[:80]
            if not clean_name:
                raise ValueError("项目名称不能为空。")
            fields.append("name = ?")
            values.append(clean_name)
        if description is not None:
            fields.append("description = ?")
            values.append(description.strip()[:400])
        if not fields:
            return self.get(project_id, owner_id)
        now = datetime.now().isoformat(timespec="seconds")
        fields.append("updated_at = ?")
        values.append(now)
        clause, params = _owner_clause("owner_id", owner_id)
        with self._lock, closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                f"UPDATE projects SET {', '.join(fields)} WHERE project_id = ? AND {clause}",
                [*values, project_id, *params],
            )
            if not cursor.rowcount:
                return None
        return self.get(project_id, owner_id)

    def delete(self, project_id: str, owner_id: str | None) -> bool:
        p_clause, p_params = _owner_clause("owner_id", owner_id)
        t_clause, t_params = _owner_clause("client_id", owner_id)
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            exists = conn.execute(
                f"SELECT 1 FROM projects WHERE project_id = ? AND {p_clause}",
                [project_id, *p_params],
            ).fetchone()
            if not exists:
                return False
            # Never delete the user's video tasks; simply unassign them.
            conn.execute(
                f"UPDATE tasks SET project_id = NULL WHERE project_id = ? AND {t_clause}",
                [project_id, *t_params],
            )
            conn.execute("DELETE FROM project_messages WHERE project_id = ?", (project_id,))
            conn.execute(f"DELETE FROM projects WHERE project_id = ? AND {p_clause}", [project_id, *p_params])
            return True

    def assign_task(self, task_id: str, project_id: str | None, owner_id: str | None) -> bool:
        """Atomically verify ownership of both task and target project before assigning."""
        t_clause, t_params = _owner_clause("client_id", owner_id)
        p_clause, p_params = _owner_clause("owner_id", owner_id)
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            task_row = conn.execute(
                f"SELECT task_id FROM tasks WHERE task_id = ? AND {t_clause}",
                [task_id, *t_params],
            ).fetchone()
            if task_row is None:
                return False
            if project_id is not None:
                proj_row = conn.execute(
                    f"SELECT project_id FROM projects WHERE project_id = ? AND {p_clause}",
                    [project_id, *p_params],
                ).fetchone()
                if proj_row is None:
                    raise LookupError("目标项目不存在。")
                conn.execute(
                    f"UPDATE projects SET updated_at = ? WHERE project_id = ? AND {p_clause}",
                    [now, project_id, *p_params],
                )
            conn.execute(
                f"UPDATE tasks SET project_id = ? WHERE task_id = ? AND {t_clause}",
                [project_id, task_id, *t_params],
            )
            return True

    def project_tasks_for_chat(
        self, project_id: str, owner_id: str | None, *, task_ids: list[str] | None = None,
    ) -> list[TaskRecord]:
        p_clause, p_params = _owner_clause("p.owner_id", owner_id)
        t_clause, t_params = _owner_clause("t.client_id", owner_id)
        sql = f"""
            SELECT t.*
            FROM tasks AS t
            JOIN projects AS p ON p.project_id = t.project_id
            WHERE p.project_id = ?
              AND {p_clause}
              AND {t_clause}
              AND t.status = 'succeeded'
              AND t.result_json IS NOT NULL
            ORDER BY t.created_at ASC, t.task_id ASC
        """
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(sql, [project_id, *p_params, *t_params]).fetchall()
        tasks: list[TaskRecord] = []
        for row in rows:
            req = AnalyzeRequest.model_validate_json(row["request_json"])
            res = AnalysisResult.model_validate_json(row["result_json"])
            tasks.append(TaskRecord(
                task_id=row["task_id"],
                status=TaskStatus(row["status"]),
                request=req,
                owner_id=row["client_id"],
                project_id=row["project_id"],
                created_at=datetime.fromisoformat(row["created_at"]),
                updated_at=datetime.fromisoformat(row["updated_at"]),
                result=res,
            ))
        if task_ids is not None:
            allowed = {t.task_id: t for t in tasks}
            if not task_ids:
                raise ValueError("请至少选择一个已完成的视频参与问答。")
            wanted: set[str] = set()
            for tid in task_ids:
                if tid not in allowed:
                    raise PermissionError("所选视频不属于当前项目或尚未分析完成。")
                wanted.add(tid)
            # Preserve deterministic (created_at, task_id) ordering regardless of client task_ids order
            # so prompt prefix and [视频 N] indices remain byte-identical across turns.
            return [t for t in tasks if t.task_id in wanted]
        return tasks

    def list_messages(self, project_id: str, owner_id: str | None, *, limit: int = 80) -> list[dict]:
        """Return the latest `limit` messages for a project in chronological order."""
        p_clause, p_params = _owner_clause("p.owner_id", owner_id)
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                f"""SELECT message_id, role, content, created_at
                    FROM (
                        SELECT m.rowid AS _rid, m.message_id, m.role, m.content, m.created_at
                        FROM project_messages m
                        JOIN projects p ON p.project_id = m.project_id
                        WHERE m.project_id = ? AND {p_clause}
                        ORDER BY m.rowid DESC LIMIT ?
                    )
                    ORDER BY _rid ASC""",
                [project_id, *p_params, limit],
            ).fetchall()
        return [
            {
                "message_id": row["message_id"],
                "role": row["role"],
                "content": row["content"],
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    def append_turn(
        self, project_id: str, owner_id: str | None, question: str, answer: str, *, expected_generation: int,
    ) -> bool:
        """Persist a Q&A turn only if project still exists and chat_generation has not advanced."""
        p_clause, p_params = _owner_clause("owner_id", owner_id)
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT chat_generation FROM projects WHERE project_id = ? AND {p_clause}",
                [project_id, *p_params],
            ).fetchone()
            if row is None or int(row["chat_generation"] or 0) != expected_generation:
                return False
            conn.execute(
                "INSERT INTO project_messages (message_id, project_id, role, content, created_at) VALUES (?, ?, 'user', ?, ?)",
                (uuid4().hex, project_id, question, now),
            )
            conn.execute(
                "INSERT INTO project_messages (message_id, project_id, role, content, created_at) VALUES (?, ?, 'assistant', ?, ?)",
                (uuid4().hex, project_id, answer, now),
            )
            conn.execute(
                f"UPDATE projects SET updated_at = ? WHERE project_id = ? AND {p_clause}",
                [now, project_id, *p_params],
            )
            return True

    def clear_messages(self, project_id: str, owner_id: str | None) -> bool:
        p_clause, p_params = _owner_clause("owner_id", owner_id)
        now = datetime.now().isoformat(timespec="seconds")
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                f"UPDATE projects SET chat_generation = chat_generation + 1, updated_at = ? "
                f"WHERE project_id = ? AND {p_clause}",
                [now, project_id, *p_params],
            )
            if not cursor.rowcount:
                return False
            conn.execute("DELETE FROM project_messages WHERE project_id = ?", (project_id,))
            return True


def build_project_context(
    tasks: list[TaskRecord], *, max_chars: int = PROJECT_CONTEXT_MAX_CHARS,
) -> tuple[str, list[dict], dict]:
    """Assemble full transcripts across project videos with fair water-filling truncation."""
    items: list[tuple[TaskRecord, str, str]] = []
    for task in tasks:
        if task.result is None:
            continue
        raw = task.result.transcript.strip()
        if not raw and task.result.segments:
            raw = "\n".join(s.text.strip() for s in task.result.segments if s.text.strip())
        if not raw:
            continue
        title = (task.result.title or task.result.media.title or task.request.label or task.task_id[:8]).strip()
        items.append((task, title, raw))

    if not items:
        return "", [], {"video_count": 0, "included_chars": 0, "total_chars": 0, "truncated": False, "truncated_task_ids": []}

    total_chars = sum(len(text) for _, _, text in items)
    trunc_suffix = "\n[...该视频后续逐字稿因上下文预算已截断...]"
    safe_titles = [
        title.replace('"', "'").replace("\n", " ").replace("<", "＜").replace(">", "＞")
        for _, title, _ in items
    ]
    # Account for exact XML tag, title, separator, and possible truncation-marker overhead.
    wrapper_overhead = sum(
        len(f'<source_transcript index="{idx}" title="{st}">\n\n</source_transcript>') + len(trunc_suffix) + 2
        for idx, st in enumerate(safe_titles, 1)
    )
    body_budget = max(len(items), max_chars - wrapper_overhead)
    # Fair water-filling allocation so short videos are never cut when long videos exceed budget.
    lengths = [len(text) for _, _, text in items]
    allocations = list(lengths)
    if total_chars > body_budget:
        remaining_budget = body_budget
        remaining_indices = list(range(len(items)))
        allocations = [0] * len(items)
        while remaining_indices:
            share = max(1, remaining_budget // len(remaining_indices))
            fit = [i for i in remaining_indices if lengths[i] <= share]
            if not fit:
                per = remaining_budget // len(remaining_indices)
                extra = remaining_budget - per * len(remaining_indices)
                for pos, idx in enumerate(remaining_indices):
                    allocations[idx] = per + (1 if pos < extra else 0)
                break
            for i in fit:
                allocations[i] = lengths[i]
                remaining_budget -= lengths[i]
            remaining_indices = [i for i in remaining_indices if lengths[i] > share]

    sections: list[str] = []
    sources: list[dict] = []
    truncated_ids: list[str] = []
    included_chars = 0
    for idx, ((task, title, text), safe_title, alloc) in enumerate(zip(items, safe_titles, allocations), 1):
        cut = len(text) > alloc
        body = text[:alloc] + (trunc_suffix if cut else "")
        included_chars += min(len(text), alloc)
        if cut:
            truncated_ids.append(task.task_id)
        safe_body = body.replace("<", "＜").replace(">", "＞")
        sections.append(f'<source_transcript index="{idx}" title="{safe_title}">\n{safe_body}\n</source_transcript>')
        sources.append({
            "index": idx,
            "task_id": task.task_id,
            "title": title,
            "chars": len(text),
            "included_chars": min(len(text), alloc),
            "truncated": cut,
        })

    assembled = "\n\n".join(sections)
    if len(assembled) > max_chars:
        assembled = assembled[: max(1, max_chars - 24)].rstrip() + "\n[...超出预算已截断...]"
    diagnostics = {
        "video_count": len(items),
        "included_chars": included_chars,
        "total_chars": total_chars,
        "truncated": bool(truncated_ids) or len(assembled) < sum(len(s) for s in sections),
        "truncated_task_ids": truncated_ids,
    }
    return assembled, sources, diagnostics
