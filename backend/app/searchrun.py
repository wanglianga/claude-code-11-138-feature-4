"""查找查询执行：三元组索引只筛候选，连续正文逐字核验。

- 候选筛选读索引文件（计入索引读取字节），被筛掉的成员不解码、不扫描；
- 命中的最终判定只来自连续正文上的字面子串查找（textscan.literal_match_ranges），
  三个码点分散出现不会被当成子串；
- 少于三个码点的词没有三元组，全部成员进入正文核验，仍按同一套连续匹配口径；
- 每次查询单独核算实际解码/扫描字节与索引读取字节，与首次准备成本分开呈现；
- 点击命中时按成员序号链从当前源包逐层重开真实原文，显示窗口带码点与字节双口径范围。
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import textscan
from .engine import node_id_for
from .textscan import NotUtf8TextError, cp_to_byte_span, literal_match_ranges
from .zipreader import ZipRejectedError, extract_entry_bytes, parse_archive_bytes

WINDOW_CONTEXT_CP = 40


class SourceChangedError(RuntimeError):
    """源包已更换：旧结果只能作为旧包记录，不能跳入新同名成员。"""


@dataclass
class QueryHit:
    node_id: str
    chain: list[int]
    depth: int
    name: str
    display_path: str
    crc32: str
    cp_start: int
    cp_end: int
    byte_start: int
    byte_end: int
    snippet: str
    snippet_cp_start: int
    snippet_cp_end: int
    snippet_byte_start: int
    snippet_byte_end: int


@dataclass
class QueryNotSearched:
    node_id: str
    chain: list[int]
    name: str
    display_path: str
    reason: str


@dataclass
class QueryReport:
    term: str
    status: str                       # completed | cancelled
    hits: list[QueryHit] = field(default_factory=list)
    nodes_total: int = 0
    nodes_candidate: int = 0          # 通过索引候选、实际解码扫描的成员
    nodes_filtered_by_index: int = 0
    nodes_with_hits: int = 0
    decoded_bytes: int = 0            # 本次实际解码/扫描的原文字节
    index_bytes_read: int = 0         # 本次读取索引文件的字节
    not_searched: list[QueryNotSearched] = field(default_factory=list)
    coverage_boundary: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


def _load_index(nodes_dir: Path, node_id: str) -> frozenset[str]:
    path = nodes_dir / f"{node_id}.trigram.json"
    return frozenset(json.loads(path.read_text(encoding="utf-8")))


def _meta_paths(nodes_dir: Path) -> list[Path]:
    def sort_key(p: Path):
        head = p.name.split(".")[0]
        return [0] if head == "0" else [int(x) for x in head.split("-")[1:]]

    return sorted(nodes_dir.glob("*.meta.json"), key=sort_key)


def run_query(store_dir: Path, term: str, cancel_check=None) -> QueryReport:
    """对一次准备好的会话执行一次查询。term 为区分大小写的字面词。"""
    if not term:
        raise ValueError("查找词不能为空")
    nodes_dir = Path(store_dir) / "nodes"
    metas = _meta_paths(nodes_dir)
    report = QueryReport(term=term, status="completed", nodes_total=len(metas))

    processed: set[str] = set()
    for meta_path in metas:
        if cancel_check and cancel_check():
            report.status = "cancelled"
            break
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        node_id = meta["node_id"]
        index_path = nodes_dir / f"{node_id}.trigram.json"
        report.index_bytes_read += index_path.stat().st_size
        index_set = _load_index(nodes_dir, node_id)
        if not textscan.index_could_contain(term, index_set):
            report.nodes_filtered_by_index += 1
            processed.add(node_id)
            continue
        # 候选通过：读取缓存副本做连续正文核验
        copy_path = nodes_dir / f"{node_id}.bin"
        payload = copy_path.read_bytes()
        report.decoded_bytes += len(payload)
        report.nodes_candidate += 1
        try:
            text = textscan.strict_decode(payload)
        except NotUtf8TextError as exc:  # 准备阶段已拦截，防御性处理
            report.not_searched.append(QueryNotSearched(
                node_id, meta["chain"], meta["name"], meta["display_path"], str(exc)))
            processed.add(node_id)
            continue
        ranges = literal_match_ranges(text, term)
        processed.add(node_id)
        if not ranges:
            # 索引只证明“可能包含”，连续核验未命中即无命中
            continue
        report.nodes_with_hits += 1
        for h in ranges:
            snip_cp_start = max(0, h.cp_start - WINDOW_CONTEXT_CP)
            snip_cp_end = min(len(text), h.cp_end + WINDOW_CONTEXT_CP)
            snip_byte_start, snip_byte_end = cp_to_byte_span(text, snip_cp_start, snip_cp_end)
            report.hits.append(QueryHit(
                node_id=node_id, chain=meta["chain"], depth=meta["depth"],
                name=meta["name"], display_path=meta["display_path"], crc32=meta["crc32"],
                cp_start=h.cp_start, cp_end=h.cp_end,
                byte_start=h.byte_start, byte_end=h.byte_end,
                snippet=text[snip_cp_start:snip_cp_end],
                snippet_cp_start=snip_cp_start, snippet_cp_end=snip_cp_end,
                snippet_byte_start=snip_byte_start, snippet_byte_end=snip_byte_end,
            ))

    if report.status == "cancelled":
        # 取消点之后的成员一个都没有处理，逐条补成未查并给出覆盖边界
        for meta_path in metas:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta["node_id"] in processed:
                continue
            report.not_searched.append(QueryNotSearched(
                meta["node_id"], meta["chain"], meta["name"], meta["display_path"],
                "cancel: 查询取消后未轮询到该成员，不计入查无命中",
            ))
        report.coverage_boundary = (
            f"取消边界：本次仅实际扫描 {report.nodes_candidate} 个候选成员、"
            f"解码 {report.decoded_bytes} 字节；未查成员已逐条列出，不计入“查无命中”。"
        )
    else:
        report.coverage_boundary = (
            f"本次覆盖全部 {report.nodes_total} 个已准备文本成员：索引筛除 "
            f"{report.nodes_filtered_by_index} 个，实际解码扫描 {report.nodes_candidate} 个、"
            f"{report.decoded_bytes} 字节。"
        )
    return report


def read_member_by_chain(outer_bytes: bytes, chain: list[int]) -> tuple[dict, bytes]:
    """按中央目录序号链从外包逐层打开，返回末端成员的元信息与原始字节。

    层级由 chain 长度决定，不解析显示路径中的分隔符。
    """
    if not chain:
        raise ValueError("成员序号链为空（外包自身不是成员）")
    payload = outer_bytes
    archive = parse_archive_bytes(payload, path="<outer>")
    walked: list[int] = []
    entry = None
    for seq in chain:
        entry = next((e for e in archive.entries if e.seq == seq), None)
        if entry is None:
            raise ZipRejectedError(f"成员链 {chain} 在第 {seq} 跳断裂，源包结构与记录不符")
        walked.append(seq)
        payload = extract_entry_bytes(payload, entry)
        if len(walked) < len(chain):
            archive = parse_archive_bytes(payload, path=f"<inner:{node_id_for(walked)}>")
    assert entry is not None
    return {
        "seq": entry.seq, "name": entry.name, "method": entry.method_name,
        "crc32": f"{entry.crc32:08x}", "uncompressed_size": entry.uncompressed_size,
        "chain": list(chain),
    }, payload


def open_original_window(outer_bytes: bytes, chain: list[int],
                         cp_start: int, cp_end: int,
                         context_cp: int = WINDOW_CONTEXT_CP) -> dict:
    """从当前源包按链重开真实原文，返回命中处窗口（码点+字节双口径）。"""
    meta, payload = read_member_by_chain(outer_bytes, chain)
    try:
        text = textscan.strict_decode(payload)
    except NotUtf8TextError as exc:
        raise SourceChangedError(f"成员当前内容不是严格 UTF-8，无法开窗: {exc}") from exc
    if cp_start < 0 or cp_end > len(text) or cp_start >= cp_end:
        raise ValueError("请求的码点范围超出当前成员正文长度")
    win_cp_start = max(0, cp_start - context_cp)
    win_cp_end = min(len(text), cp_end + context_cp)
    win_byte_start, win_byte_end = cp_to_byte_span(text, win_cp_start, win_cp_end)
    hit_byte_start, hit_byte_end = cp_to_byte_span(text, cp_start, cp_end)
    return {
        "member": meta,
        "text_cp_length": len(text),
        "text_byte_length": len(payload),
        "window": {
            "text": text[win_cp_start:win_cp_end],
            "cp_start": win_cp_start, "cp_end": win_cp_end,
            "byte_start": win_byte_start, "byte_end": win_byte_end,
        },
        "hit": {
            "cp_start": cp_start, "cp_end": cp_end,
            "byte_start": hit_byte_start, "byte_end": hit_byte_end,
            "matched": text[cp_start:cp_end],
        },
    }
