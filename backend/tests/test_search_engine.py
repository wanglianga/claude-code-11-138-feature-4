"""嵌套递归引擎测试：身份链、配额口径、问题分类、损坏隔离。"""
import io
import zipfile

import pytest

from app import searchrun
from app.engine import PreparationEngine, display_path_of, node_id_for
from app.samples import build_nested_search_zip
from app.textscan import NotUtf8TextError


def _zip(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


@pytest.fixture()
def nested_bytes(tmp_path):
    p = tmp_path / "nested.zip"
    build_nested_search_zip(p)
    return p.read_bytes()


@pytest.fixture()
def store(tmp_path):
    return tmp_path / "store"


QUOTA = {"max_depth": 3, "max_item_bytes": 8 * 1024 * 1024,
         "max_total_bytes": 32 * 1024 * 1024}


def test_node_identity_is_seq_chain_not_display_string():
    assert node_id_for([]) == "0"
    assert node_id_for([2, 1]) == "0-2-1"
    # 显示路径仅用于阅读，含明显分隔标记，不作为层级解析依据
    d = display_path_of("a.zip !/ b", "notes.txt")
    assert d == "a.zip !/ b !/ notes.txt"


def test_prepare_classifies_all_problem_kinds(store, nested_bytes):
    report = PreparationEngine(store, QUOTA).run(nested_bytes)
    cats = {p.category for p in report.problems}
    # 样本覆盖：坏流、非法路径、非 UTF-8、不参与成员（深度足够时无 depth 未进入）
    assert {"bad_zip_stream", "unsafe_path", "non_utf8_text", "not_eligible"} <= cats


def test_root_and_inner_same_name_are_distinct_nodes(store, nested_bytes):
    report = PreparationEngine(store, QUOTA).run(nested_bytes)
    notes = [t for t in report.prepared_texts if t.name == "notes.txt"]
    chains = {tuple(t.chain) for t in notes}
    # 根层 [1] 与内包 [2,1] 同名但身份不同
    assert (1,) in chains and (2, 1) in chains
    # 两份副本都落盘且互不覆盖
    for t in notes:
        assert (store / "nodes" / f"{t.node_id}.bin").is_file()


def test_broken_inner_zip_keeps_sibling_results(store, nested_bytes):
    report = PreparationEngine(store, QUOTA).run(nested_bytes)
    # 损坏内包被单列，兄弟内包 deep.zip 的文本仍被准备
    assert any(p.category == "bad_zip_stream" for p in report.problems)
    deep = [t for t in report.prepared_texts if t.name == "deep/notes.txt"]
    assert len(deep) == 1
    # 整体状态仍为 prepared，没有伪称失败
    assert report.status == "prepared"


def test_quota_counts_original_bytes_including_cached_copies(store, nested_bytes):
    report = PreparationEngine(store, QUOTA).run(nested_bytes)
    # 范围用量 = 所有纳入成员原文字节（含已解压但随后判为非 UTF-8、不落副本的成员）；
    # 副本只为成功缓存的成员写入，因此 0 < 副本 <= 范围，缓存同样占本次额度。
    assert report.range_bytes_used > 0
    assert 0 < report.copy_bytes_total <= report.range_bytes_used
    # 索引字节单独统计
    assert report.index_bytes_total > 0
    assert all(t.index_bytes > 0 for t in report.prepared_texts)


def test_depth_zero_does_not_enter_any_inner_zip(store, nested_bytes):
    quota = {**QUOTA, "max_depth": 0}
    report = PreparationEngine(store, quota).run(nested_bytes)
    depth_blocked = [p for p in report.problems
                     if p.category == "not_entered" and "depth" in p.reason]
    # 三个 .zip 成员（notes/deep/broken）都应被深度挡住
    assert len(depth_blocked) == 3
    assert all(t.depth == 1 for t in report.prepared_texts)


def test_total_limit_marks_remaining_as_not_entered(store, nested_bytes):
    quota = {**QUOTA, "max_total_bytes": 2048}
    report = PreparationEngine(store, quota).run(nested_bytes)
    assert report.status == "limit_reached"
    blocked = [p for p in report.problems if "total" in p.reason]
    assert blocked, "到限后必须有未进入成员"
    # 用量不得超过声明总量
    assert report.range_bytes_used <= 2048


def test_item_limit_rejects_oversized_member(store):
    big = "x" * 5000
    inner = _zip({"inner.txt": big.encode()})
    outer = _zip({"p.zip": inner, "keep.txt": b"hello"})
    quota = {"max_depth": 2, "max_item_bytes": 100, "max_total_bytes": 1_000_000}
    report = PreparationEngine(store, quota).run(outer)
    blocked = [p for p in report.problems if p.category == "not_entered" and "item" in p.reason]
    assert blocked
    # 兄弟成员 keep.txt 不受影响
    assert any(t.name == "keep.txt" for t in report.prepared_texts)


def test_cancel_leaves_explicit_coverage_boundary(store, nested_bytes):
    calls = {"n": 0}

    def cancel_after_few():
        calls["n"] += 1
        return calls["n"] > 2  # 处理几个成员后请求取消

    report = PreparationEngine(store, QUOTA, cancel_check=cancel_after_few).run(nested_bytes)
    assert report.status == "cancelled"
    assert "取消边界" in report.coverage_boundary
    assert any(p.category == "not_entered" and "cancel" in p.reason for p in report.problems)


def test_non_zip_and_non_text_members_are_not_eligible(tmp_path, store):
    outer = _zip({"a.txt": "kw".encode(), "b.bin": b"\x00\x01", "c.md": "# m".encode()})
    report = PreparationEngine(store, QUOTA).run(outer)
    assert any(p.category == "not_eligible" and p.name == "b.bin" for p in report.problems)
    names = {t.name for t in report.prepared_texts}
    assert names == {"a.txt", "c.md"}


def test_only_zip_suffix_members_are_recursed(tmp_path, store):
    # 名字是 zip 但内容打不开 -> bad_zip_stream；普通文件即使内容是 zip 字节也不递归
    inner_bytes = _zip({"x.txt": "kw".encode()})
    outer = _zip({"real.zip": inner_bytes, "fakezip.txt": inner_bytes})
    report = PreparationEngine(store, QUOTA).run(outer)
    # real.zip 进入并准备其 x.txt
    assert any(t.name == "x.txt" for t in report.prepared_texts)
    # fakezip.txt 按文本处理（内容非 UTF-8 会被判 non_utf8，而不是被递归）
    assert any(p.category == "non_utf8_text" and p.name == "fakezip.txt"
               for p in report.problems)


def test_query_continuous_verification_rejects_split_chars(store, nested_bytes):
    PreparationEngine(store, QUOTA).run(nested_bytes)
    # 完整词命中
    r = searchrun.run_query(store, "MAGICWORD")
    assert r.nodes_with_hits >= 3
    # 把三个码点拆开的词不会命中
    r_bad = searchrun.run_query(store, "MAG XWORD")
    assert r_bad.nodes_with_hits == 0


def test_cross_chunk_term_is_found_and_byte_mapped(store, nested_bytes):
    PreparationEngine(store, QUOTA).run(nested_bytes)
    r = searchrun.run_query(store, "CROSSCHUNK")
    assert len(r.hits) == 2
    # 第一处跨过 64KiB：码点起点 65531，字节起点相同（前缀为 ASCII）
    first = r.hits[0]
    assert first.byte_start == 65531 and first.byte_end == 65541
    # 第二处前有多字节字符，码点与字节偏移必然不同
    second = r.hits[1]
    assert second.byte_start > second.cp_start


def test_corrupt_archive_bytes_raise_not_silent(tmp_path, store):
    from app.zipreader import ZipRejectedError
    p = tmp_path / "fake.zip"
    p.write_bytes(b"not a zip at all" * 5)
    with pytest.raises(ZipRejectedError):
        PreparationEngine(store, QUOTA).run(p.read_bytes())
