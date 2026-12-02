"""嵌套内容查找的会话管理器。

会话生命周期：
  preparing -> prepared | limit_reached | cancelled | failed
准备在后台线程递归展开；取消只登记请求，引擎在成员边界观察后停止并留下覆盖边界。
查询在已准备的副本+索引上执行（同步、受配额约束），索引只筛候选、连续正文核验。
源包更换后：会话记录保留可查，但按链开窗会被拒绝（旧结果不能跳入新同名成员）。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from pathlib import Path

from . import searchrun
from .db import row_to_search_query, row_to_search_session
from .engine import PreparationEngine, fingerprint_bytes
from .searchrun import SourceChangedError, open_original_window

SEARCHABLE_PREP_STATUSES = ("prepared", "limit_reached", "cancelled")


class SearchManagerError(RuntimeError):
    pass


class SearchManager:
    def __init__(self, workspace: Path, db, archive_path_resolver):
        self.ws = Path(workspace).resolve()
        self.search_dir = self.ws / "searches"
        self.search_dir.mkdir(parents=True, exist_ok=True)
        self.db = db
        self._resolve_archive = archive_path_resolver
        self._threads_guard = threading.Lock()

    # ---------------- 会话 ----------------
    def recover_on_startup(self) -> list[dict]:
        """进程重启后处理孤儿状态：未完成的准备/查询标记为失败，不假装仍在运行。"""
        summaries: list[dict] = []
        for row in self.db.query("SELECT id FROM search_sessions WHERE status='preparing'"):
            sid = row["id"]
            self._update(sid, status="failed",
                         progress_json={"phase": "failed",
                                        "error": "进程在准备过程中重启，会话未完成，可重新创建"})
            summaries.append({"session_id": sid, "result": "preparing_interrupted"})
        for row in self.db.query("SELECT id, report_json FROM search_queries WHERE status='running'"):
            self.db.execute(
                "UPDATE search_queries SET status=?, report_json=? WHERE id=?",
                ("failed", json.dumps(
                    {"error": "进程在查询过程中重启，查询未完成"}, ensure_ascii=False),
                 row["id"]),
            )
            summaries.append({"query_id": row["id"], "result": "query_interrupted"})
        return summaries

    def create_session(self, archive_id: str, quota: dict) -> dict:
        for key in ("max_depth", "max_item_bytes", "max_total_bytes"):
            if key not in quota or int(quota[key]) < 0:
                raise SearchManagerError(f"配额 {key} 缺失或为负数")
        if int(quota["max_item_bytes"]) <= 0 or int(quota["max_total_bytes"]) <= 0:
            raise SearchManagerError("字节配额必须为正数")
        archive_path = self._resolve_archive(archive_id)
        outer = archive_path.read_bytes()
        source_sha = fingerprint_bytes(outer)
        session_id = uuid.uuid4().hex[:12]
        store = self.search_dir / session_id
        store.mkdir(parents=True, exist_ok=False)
        now = time.time()
        self.db.execute(
            "INSERT INTO search_sessions(id, archive_id, source_sha256, quota_json, status,"
            " prep_report_json, progress_json, cancel_requested, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (session_id, archive_id, source_sha, json.dumps(quota), "preparing",
             "{}", json.dumps({"phase": "preparing"}), 0, now, now),
        )
        thread = threading.Thread(
            target=self._prepare_worker,
            args=(session_id, store, quota),
            daemon=True,
        )
        thread.start()
        return self.get_session(session_id)

    def _cancel_flag(self, session_id: str):
        def check() -> bool:
            row = self.db.query_one(
                "SELECT cancel_requested FROM search_sessions WHERE id=?", (session_id,)
            )
            return bool(row and row["cancel_requested"])
        return check

    def _prepare_worker(self, session_id: str, store: Path, quota: dict) -> None:
        def on_progress(p):
            self._update(session_id, progress_json={"phase": "preparing", **p})

        try:
            row = self.db.query_one(
                "SELECT archive_id FROM search_sessions WHERE id=?", (session_id,)
            )
            archive_path = self._resolve_archive(row["archive_id"])
            outer = archive_path.read_bytes()
            engine = PreparationEngine(
                store, quota, cancel_check=self._cancel_flag(session_id),
                on_progress=on_progress,
            )
            report = engine.run(outer)
        except Exception as exc:  # 外包本身损坏等致命错误
            self._update(session_id, status="failed",
                         progress_json={"phase": "failed", "error": str(exc)})
            return
        status = report.status
        self._update(
            session_id, status=status,
            prep_report_json=report.to_dict(),
            progress_json={"phase": status,
                           "range_bytes_used": report.range_bytes_used,
                           "admitted_members": report.admitted_members,
                           "prepared_texts": len(report.prepared_texts),
                           "problems": len(report.problems)},
        )

    def request_cancel(self, session_id: str) -> dict:
        session = self.get_session(session_id)
        if session["status"] != "preparing":
            raise SearchManagerError("仅准备中的会话可以取消")
        self._update(session_id, cancel_requested=1)
        return self.get_session(session_id)

    def get_session(self, session_id: str) -> dict:
        row = self.db.query_one(
            "SELECT * FROM search_sessions WHERE id=?", (session_id,)
        )
        if row is None:
            raise SearchManagerError("查找会话不存在")
        return row_to_search_session(row)

    def list_sessions(self) -> list[dict]:
        rows = self.db.query("SELECT id FROM search_sessions ORDER BY created_at")
        return [self.get_session(r["id"]) for r in rows]

    def _update(self, session_id: str, **fields) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        params = tuple(
            json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
            for k, v in fields.items()
        )
        self.db.execute(
            f"UPDATE search_sessions SET {sets} WHERE id=?", (*params, session_id)
        )

    # ---------------- 源包指纹 ----------------
    def current_source_sha(self, session_id: str) -> tuple[str, str, bool]:
        session = self.get_session(session_id)
        archive_path = self._resolve_archive(session["archive_id"])
        current = fingerprint_bytes(archive_path.read_bytes())
        return current, session["source_sha256"], current == session["source_sha256"]

    # ---------------- 查询 ----------------
    def run_query(self, session_id: str, term: str) -> dict:
        session = self.get_session(session_id)
        if session["status"] not in SEARCHABLE_PREP_STATUSES:
            raise SearchManagerError(
                f"会话状态 {session['status']} 不允许查询（准备未完成或失败）"
            )
        if not term:
            raise SearchManagerError("查找词不能为空")
        store = self.search_dir / session_id
        query_id = uuid.uuid4().hex[:12]
        now = time.time()
        self.db.execute(
            "INSERT INTO search_queries(id, session_id, term, status, report_json, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (query_id, session_id, term, "running", "{}", now),
        )
        try:
            report = searchrun.run_query(store, term,
                                         cancel_check=self._cancel_flag(session_id))
        except Exception as exc:
            self.db.execute(
                "UPDATE search_queries SET status=?, report_json=? WHERE id=?",
                ("failed", json.dumps({"error": str(exc)}, ensure_ascii=False), query_id),
            )
            raise
        payload = report.to_dict()
        # 把准备阶段的覆盖口径并入每次查询，避免把部分覆盖误读为全包已查
        payload["prep_status"] = session["status"]
        payload["prep_coverage_boundary"] = session["prep_report_json"].get(
            "coverage_boundary", "")
        self.db.execute(
            "UPDATE search_queries SET status=?, report_json=? WHERE id=?",
            (report.status, json.dumps(payload, ensure_ascii=False), query_id),
        )
        return self.get_query(query_id)

    def get_query(self, query_id: str) -> dict:
        row = self.db.query_one("SELECT * FROM search_queries WHERE id=?", (query_id,))
        if row is None:
            raise SearchManagerError("查询不存在")
        return row_to_search_query(row)

    def list_queries(self, session_id: str) -> list[dict]:
        rows = self.db.query(
            "SELECT id FROM search_queries WHERE session_id=? ORDER BY created_at",
            (session_id,),
        )
        return [self.get_query(r["id"]) for r in rows]

    # ---------------- 命中开窗 ----------------
    def open_hit_window(self, session_id: str, chain: list[int],
                        cp_start: int, cp_end: int) -> dict:
        session = self.get_session(session_id)
        archive_path = self._resolve_archive(session["archive_id"])
        current_sha = fingerprint_bytes(archive_path.read_bytes())
        if current_sha != session["source_sha256"]:
            raise SourceChangedError(
                "源包已更换：旧命中只属于旧包记录，不能跳入新同名成员"
                f"（旧指纹 {session['source_sha256'][:12]}，新指纹 {current_sha[:12]}）"
            )
        if not isinstance(chain, list) or not chain or any(not isinstance(s, int) for s in chain):
            raise SearchManagerError("成员序号链必须是非空整数数组")
        return open_original_window(archive_path.read_bytes(), chain, cp_start, cp_end)

    # ---------------- 导出 ----------------
    def export_manifest(self, session_id: str) -> dict:
        session = self.get_session(session_id)
        prep = session["prep_report_json"]
        try:
            _, _, source_ok = self.current_source_sha(session_id)
        except SearchManagerError:
            source_ok = False
        queries = []
        for q in self.list_queries(session_id):
            report = q["report_json"]
            queries.append({
                "query_id": q["id"], "term": q["term"], "status": q["status"],
                "hits": [
                    {
                        "source_chain": h["chain"], "node_id": h["node_id"],
                        "display_path": h["display_path"], "depth": h["depth"],
                        "crc32": h["crc32"],
                        "cp_range": [h["cp_start"], h["cp_end"]],
                        "byte_range": [h["byte_start"], h["byte_end"]],
                    }
                    for h in report.get("hits", [])
                ],
                "no_hit_nodes": report.get("nodes_candidate", 0)
                - report.get("nodes_with_hits", 0),
                "not_searched": report.get("not_searched", []),
                "decoded_bytes": report.get("decoded_bytes", 0),
                "index_bytes_read": report.get("index_bytes_read", 0),
                "coverage_boundary": report.get("coverage_boundary", ""),
            })
        return {
            "session_id": session_id,
            "archive_id": session["archive_id"],
            "source_sha256": session["source_sha256"],
            "source_currently_matches": source_ok,
            "quota": session["quota_json"],
            "quota_basis": (
                "max_depth=可进入内包层数（外包深度0）；max_item_bytes=单成员实际展开上限；"
                "max_total_bytes=本次范围累计原文字节，缓存副本同样占用"
            ),
            "prep_status": session["status"],
            "prep_coverage_boundary": prep.get("coverage_boundary", ""),
            "range_bytes_used": prep.get("range_bytes_used", 0),
            "copy_bytes_total": prep.get("copy_bytes_total", 0),
            "index_bytes_total": prep.get("index_bytes_total", 0),
            "prepared_texts": [
                {
                    "source_chain": t["chain"], "node_id": t["node_id"],
                    "display_path": t["display_path"], "depth": t["depth"],
                    "expanded_bytes": t["expanded_bytes"],
                    "index_bytes": t["index_bytes"], "crc32": t["crc32"],
                }
                for t in prep.get("prepared_texts", [])
            ],
            "problems": prep.get("problems", []),
            "queries": queries,
            "exported_at": time.time(),
        }
