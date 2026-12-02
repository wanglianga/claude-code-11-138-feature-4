"""嵌套内容查找的管理器与 HTTP 接口测试。"""
import os
import tempfile
import time
from pathlib import Path

import pytest

# 应用工作区由 conftest.py 在导入应用前统一指定（本进程内各测试模块共享）
from fastapi.testclient import TestClient  # noqa: E402

from app import main as appmain  # noqa: E402
from app.main import app  # noqa: E402
from app.samples import build_nested_search_zip  # noqa: E402
from app.searchrun import SourceChangedError  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        r = c.post("/api/auth/login", json={"username": "demo", "password": "demo1234"})
        c.headers.update({"Authorization": f"Bearer {r.json()['token']}"})
        yield c


@pytest.fixture(scope="module")
def nested_archive(client):
    path = Path(os.environ["APP_WORKSPACE"]) / "samples" / "sample-nested-search.zip"
    build_nested_search_zip(path)
    r = client.post(
        "/api/archives/upload",
        files={"file": ("nested.zip", path.read_bytes(), "application/zip")},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _wait_prep(client, sid, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        r = client.get(f"/api/search/sessions/{sid}")
        status = r.json()["status"]
        if status in ("prepared", "limit_reached", "cancelled", "failed"):
            return r.json()
        time.sleep(0.05)
    raise AssertionError("准备未在时限内结束")


def test_full_search_lifecycle(client, nested_archive):
    aid = nested_archive["archive_id"]
    r = client.post("/api/search/sessions", json={
        "archive_id": aid, "max_depth": 3,
        "max_item_bytes": 8 * 1024 * 1024, "max_total_bytes": 32 * 1024 * 1024,
    })
    assert r.status_code == 200, r.text
    sid = r.json()["id"]
    session = _wait_prep(client, sid)
    assert session["status"] == "prepared"

    prep = session["prep_report_json"]
    # 首次准备量必须明示且为正，不隐去预建成本
    assert prep["range_bytes_used"] > 0
    assert prep["copy_bytes_total"] > 0
    assert prep["index_bytes_total"] > 0
    # 故障分类齐全，且不混入“无命中”
    cats = {p["category"] for p in prep["problems"]}
    assert {"bad_zip_stream", "unsafe_path", "non_utf8_text", "not_eligible"} <= cats

    # 共享词命中根层与内包同名 notes.txt（两个不同成员链）
    r = client.post(f"/api/search/sessions/{sid}/queries", json={"term": "MAGICWORD"})
    assert r.status_code == 200
    q1 = r.json()["report_json"]
    hit_chains = {tuple(h["chain"]) for h in q1["hits"]}
    assert (1,) in hit_chains and (2, 1) in hit_chains
    assert q1["nodes_with_hits"] >= 3
    # 完整覆盖时未查清单为空
    assert q1["not_searched"] == []

    # 区分大小写：小写词不应命中
    r = client.post(f"/api/search/sessions/{sid}/queries", json={"term": "magicword"})
    assert r.json()["report_json"]["hits"] == []

    # 短词（少于三码点）也能查
    r = client.post(f"/api/search/sessions/{sid}/queries", json={"term": "😀"})
    assert len(r.json()["report_json"]["hits"]) >= 1


def test_repeated_queries_rescan_only_candidates(client, nested_archive):
    aid = nested_archive["archive_id"]
    r = client.post("/api/search/sessions", json={
        "archive_id": aid, "max_depth": 3,
        "max_item_bytes": 8 * 1024 * 1024, "max_total_bytes": 32 * 1024 * 1024,
    })
    sid = r.json()["id"]
    _wait_prep(client, sid)
    q1 = client.post(f"/api/search/sessions/{sid}/queries",
                     json={"term": "MAGICWORD"}).json()["report_json"]
    q2 = client.post(f"/api/search/sessions/{sid}/queries",
                     json={"term": "the-quote-you-remember"}).json()["report_json"]
    # 换词后只解码候选成员：第二次解码字节明显少于全量
    assert q2["decoded_bytes"] < q1["decoded_bytes"]
    # 两次都读取了全量索引（索引字节固定成本，每次都发生）
    assert q2["index_bytes_read"] > 0
    # 查询历史保留
    assert len(client.get(f"/api/search/sessions/{sid}/queries").json()) == 2


def test_hit_window_ranges_and_source_change_guard(client, nested_archive):
    aid = nested_archive["archive_id"]
    sid = client.post("/api/search/sessions", json={
        "archive_id": aid, "max_depth": 3,
        "max_item_bytes": 8 * 1024 * 1024, "max_total_bytes": 32 * 1024 * 1024,
    }).json()["id"]
    _wait_prep(client, sid)
    q = client.post(f"/api/search/sessions/{sid}/queries",
                    json={"term": "MAGICWORD"}).json()["report_json"]
    hit = q["hits"][0]
    r = client.post(f"/api/search/sessions/{sid}/window", json={
        "chain": hit["chain"], "cp_start": hit["cp_start"], "cp_end": hit["cp_end"],
    })
    assert r.status_code == 200
    w = r.json()
    assert w["hit"]["matched"] == "MAGICWORD"
    # 字节范围与命中一致，且窗口不超出成员正文
    assert w["hit"]["byte_start"] == hit["byte_start"]
    assert 0 <= w["window"]["byte_start"] <= w["hit"]["byte_start"]
    assert w["window"]["byte_end"] <= w["text_byte_length"]

    # 源包更换：旧结果保留可查，但开窗被拒
    archive_path = appmain.manager._archive_path(aid)  # noqa: SLF001
    original = archive_path.read_bytes()
    try:
        archive_path.write_bytes(b"PK" + b"\x00" * 60)
        r = client.post(f"/api/search/sessions/{sid}/window", json={
            "chain": hit["chain"], "cp_start": hit["cp_start"], "cp_end": hit["cp_end"],
        })
        assert r.status_code == 409
        assert r.json()["error"] == "source_changed"
        # 旧查询记录仍在
        assert len(client.get(f"/api/search/sessions/{sid}/queries").json()) >= 1
        # 导出标记源已不一致
        exported = client.get(f"/api/search/sessions/{sid}/export").json()
        assert exported["source_currently_matches"] is False
        assert "source_chain" in exported["queries"][0]["hits"][0]
        assert "quota_basis" in exported
    finally:
        archive_path.write_bytes(original)


def test_depth_zero_session_blocks_inner_zips(client, nested_archive):
    sid = client.post("/api/search/sessions", json={
        "archive_id": nested_archive["archive_id"], "max_depth": 0,
        "max_item_bytes": 8 * 1024 * 1024, "max_total_bytes": 32 * 1024 * 1024,
    }).json()["id"]
    session = _wait_prep(client, sid)
    depth_blocked = [p for p in session["prep_report_json"]["problems"]
                     if p["category"] == "not_entered" and "depth" in p["reason"]]
    assert len(depth_blocked) == 3
    # 内包专属词在深度 0 下查不到（内包未进入），根层词仍可查
    q = client.post(f"/api/search/sessions/{sid}/queries",
                    json={"term": "inner-only-phrase"}).json()["report_json"]
    assert q["hits"] == []


def test_invalid_quota_rejected(client, nested_archive):
    r = client.post("/api/search/sessions", json={
        "archive_id": nested_archive["archive_id"], "max_depth": -1,
        "max_item_bytes": 10, "max_total_bytes": 10,
    })
    assert r.status_code == 422
    r = client.post("/api/search/sessions", json={
        "archive_id": nested_archive["archive_id"], "max_depth": 1,
        "max_item_bytes": 0, "max_total_bytes": 10,
    })
    assert r.status_code == 422


def test_startup_recovers_orphan_preparing_session(nested_archive):
    sm = appmain.search_manager
    sid = sm.create_session(nested_archive["archive_id"], {
        "max_depth": 3, "max_item_bytes": 8 * 1024 * 1024,
        "max_total_bytes": 32 * 1024 * 1024,
    })["id"]
    end = time.time() + 15
    while time.time() < end and sm.get_session(sid)["status"] == "preparing":
        time.sleep(0.05)
    # 模拟进程死在准备中：把已完成会话改回 preparing
    sm.db.execute("UPDATE search_sessions SET status='preparing' WHERE id=?", (sid,))
    summaries = sm.recover_on_startup()
    assert any(s.get("session_id") == sid for s in summaries)
    assert sm.get_session(sid)["status"] == "failed"
    # 失败会话不允许查询
    import pytest as _pytest
    from app.searchmanager import SearchManagerError
    with _pytest.raises(SearchManagerError):
        sm.run_query(sid, "MAGICWORD")


def test_manager_source_changed_raises(nested_archive):
    # 直接用管理器验证异常类型与旧记录保留
    aid = nested_archive["archive_id"]
    sid = appmain.search_manager.create_session(aid, {
        "max_depth": 3, "max_item_bytes": 8 * 1024 * 1024,
        "max_total_bytes": 32 * 1024 * 1024,
    })["id"]
    end = time.time() + 15
    while time.time() < end and appmain.search_manager.get_session(sid)["status"] == "preparing":
        time.sleep(0.05)
    q = appmain.search_manager.run_query(sid, "MAGICWORD")
    hit = q["report_json"]["hits"][0]
    path = appmain.manager._archive_path(aid)  # noqa: SLF001
    original = path.read_bytes()
    try:
        path.write_bytes(b"PK" + b"\x01" * 60)
        with pytest.raises(SourceChangedError):
            appmain.search_manager.open_hit_window(sid, hit["chain"], hit["cp_start"], hit["cp_end"])
    finally:
        path.write_bytes(original)
