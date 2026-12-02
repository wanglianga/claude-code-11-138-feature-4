"""嵌套 ZIP 递归引擎与查找执行器。

身份与层级口径：
- 节点身份 = 外包身份 + 逐层中央目录成员序号链（chain，外包自身为 []）；
- 显示路径只供阅读，层级只由递归进入关系决定，绝不按显示字符串里的分隔符猜层级；
- 只递归“文件名以 .zip 结尾且内容能通过严格 ZIP 基础格式打开”的成员，
  打不开的内包单列故障，不伪装成“已查无关键词”。

配额口径（每个查找会话声明一次，外包深度 0）：
- max_depth：允许打开的内包层数（外层成员深度 1；深度 d 的 .zip 成员仅在 d<=max_depth 时进入）；
- max_item_bytes：单成员展开字节上限（声明值初筛 + 实际输出复核）；
- max_total_bytes：本次范围展开总量，每层每个纳入成员的**原文字节**都累计；
  准备阶段缓存的副本同样占这份额度。

准备策略（实现者选择后者）：为已验证正文保存字节副本与码点三元组位置索引，
连续换词时少展开、少扫描；首次准备的磁盘与解码成本在报告中明示，不隐去。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path

from . import textscan
from .paths import UnsafePathError, validate_rel_path
from .textscan import NotUtf8TextError
from .zipreader import ZipRejectedError, extract_entry_bytes, parse_archive_bytes

TEXT_SUFFIXES = (".txt", ".md")
ZIP_SUFFIX = ".zip"


class SearchEngineError(RuntimeError):
    pass


@dataclass
class Problem:
    """未正常纳入查找的成员，必须分类列清，不能算成“没有关键词”。"""
    category: str            # bad_zip_stream | unsafe_path | non_utf8_text | not_entered | not_eligible
    reason: str
    chain: list[int]
    depth: int
    name: str
    display_path: str


@dataclass
class PreparedText:
    node_id: str
    chain: list[int]
    depth: int
    name: str
    display_path: str
    method: str
    crc32: str
    expanded_bytes: int
    cp_count: int
    copy_bytes: int          # 副本占用字节（= expanded_bytes，单列以便核对）
    index_bytes: int         # 三元组索引文件字节


@dataclass
class PrepReport:
    status: str                          # prepared | cancelled | limit_reached
    quota: dict
    prepared_texts: list[PreparedText]
    problems: list[Problem]
    admitted_members: int = 0
    range_bytes_used: int = 0            # 纳入成员原文字节累计（含缓存副本）
    copy_bytes_total: int = 0
    index_bytes_total: int = 0
    max_depth_reached: int = 0
    cancelled_at: str | None = None
    coverage_boundary: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        return d


def node_id_for(chain: list[int]) -> str:
    return "0" if not chain else "0-" + "-".join(str(s) for s in chain)


def display_path_of(parent_display: str, name: str) -> str:
    return name if not parent_display else f"{parent_display} !/ {name}"


def fingerprint_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class PreparationEngine:
    """按声明配额递归准备：验证正文落副本、建三元组索引，问题全部归类记录。"""

    def __init__(self, store_dir: Path, quota: dict,
                 cancel_check=None, on_progress=None):
        self.store = Path(store_dir)
        self.nodes_dir = self.store / "nodes"
        self.nodes_dir.mkdir(parents=True, exist_ok=True)
        self.max_depth = int(quota["max_depth"])
        self.max_item = int(quota["max_item_bytes"])
        self.max_total = int(quota["max_total_bytes"])
        if self.max_depth < 0 or self.max_item <= 0 or self.max_total <= 0:
            raise SearchEngineError("配额必须为非负深度与正数字节")
        self._cancel_check = cancel_check
        self._on_progress = on_progress
        self.total_used = 0
        self.admitted = 0
        self.max_depth_reached = 0
        self.texts: list[PreparedText] = []
        self.problems: list[Problem] = []
        self.copy_bytes_total = 0
        self._total_exhausted = False
        self._cancelled = False

    def _progress(self, message: str) -> None:
        if self._on_progress:
            self._on_progress({
                "message": message, "range_bytes_used": self.total_used,
                "admitted_members": self.admitted,
                "prepared_texts": len(self.texts),
                "problems": len(self.problems),
            })

    def _cancel_requested(self) -> bool:
        if not self._cancelled and self._cancel_check and self._cancel_check():
            self._cancelled = True
        return self._cancelled

    def _problem(self, category: str, reason: str, chain: list[int],
                 depth: int, name: str, display: str) -> None:
        self.problems.append(Problem(category, reason, list(chain), depth, name, display))

    def run(self, outer_bytes: bytes) -> PrepReport:
        outer = parse_archive_bytes(outer_bytes, path="<outer>")
        self._walk(outer, outer_bytes, chain=[], depth=0, display="")
        if self._cancelled:
            status = "cancelled"
            boundary = (
                f"取消边界：仅覆盖 {self.admitted} 个已纳入成员、"
                f"{self.total_used} 个原文字节；已发现但未进入的成员见 not_entered/cancel 清单，"
                "其余成员未作任何“无关键词”结论。"
            )
        elif self._total_exhausted:
            status = "limit_reached"
            boundary = (
                f"限额边界：总展开量 {self.max_total} 字节已用满，"
                "到限后发现的成员全部列入 not_entered/total，未计入已查范围。"
            )
        else:
            status = "prepared"
            boundary = (
                f"完整覆盖：递归到第 {self.max_depth_reached} 层，"
                f"纳入 {self.admitted} 个成员、累计原文字节 {self.total_used}；"
                "未能纳入的成员已在问题清单分类列出。"
            )
        return PrepReport(
            status=status,
            quota={"max_depth": self.max_depth, "max_item_bytes": self.max_item,
                   "max_total_bytes": self.max_total},
            prepared_texts=self.texts, problems=self.problems,
            admitted_members=self.admitted, range_bytes_used=self.total_used,
            copy_bytes_total=self.copy_bytes_total,
            index_bytes_total=sum(t.index_bytes for t in self.texts),
            max_depth_reached=self.max_depth_reached,
            cancelled_at="cancelled" if self._cancelled else None,
            coverage_boundary=boundary,
        )

    def _walk(self, archive, archive_bytes: bytes,
              chain: list[int], depth: int, display: str) -> None:
        for entry in archive.entries:
            if self._cancel_requested():
                self._problem("not_entered", "cancel: 取消请求到达，停止展开",
                              chain + [entry.seq], depth + 1, entry.name,
                              display_path_of(display, entry.name))
                continue
            if entry.is_dir:
                continue
            child_chain = chain + [entry.seq]
            child_depth = depth + 1
            child_display = display_path_of(display, entry.name)
            self.max_depth_reached = max(self.max_depth_reached, child_depth)

            # 总量已耗尽：只登记，不再解压任何成员
            if self._total_exhausted:
                self._problem("not_entered", "total: 总展开量已到限，成员未进入",
                              child_chain, child_depth, entry.name, child_display)
                continue

            # 非法路径：不查正文、不作为内包进入
            try:
                validate_rel_path(entry.name.rstrip("/"))
            except UnsafePathError as exc:
                self._problem("unsafe_path", f"非法路径: {exc}",
                              child_chain, child_depth, entry.name, child_display)
                continue

            is_zip = entry.name.endswith(ZIP_SUFFIX)
            is_text = entry.name.endswith(TEXT_SUFFIXES)
            if not is_zip and not is_text:
                self._problem("not_eligible", "非 .txt/..md 文本且非 .zip 成员，不参与查找",
                              child_chain, child_depth, entry.name, child_display)
                continue

            # 声明大小初筛
            if entry.uncompressed_size > self.max_item:
                self._problem(
                    "not_entered",
                    f"item: 声明展开 {entry.uncompressed_size} 超单成员限额 {self.max_item}",
                    child_chain, child_depth, entry.name, child_display,
                )
                continue

            # 实际解压并做 CRC/实际输出核验（坏压缩流在这里暴露）
            try:
                payload = extract_entry_bytes(archive_bytes, entry)
            except ZipRejectedError as exc:
                self._problem("bad_zip_stream", f"压缩流损坏或核验失败: {exc}",
                              child_chain, child_depth, entry.name, child_display)
                continue

            # 实际输出的总量复核
            if len(payload) > self.max_item:
                self._problem(
                    "not_entered",
                    f"item: 实际展开 {len(payload)} 超单成员限额 {self.max_item}",
                    child_chain, child_depth, entry.name, child_display,
                )
                continue
            if self.total_used + len(payload) > self.max_total:
                self._total_exhausted = True
                self._problem(
                    "not_entered",
                    f"total: 计入 {len(payload)} 字节将超总量限额 {self.max_total}，成员未进入",
                    child_chain, child_depth, entry.name, child_display,
                )
                continue

            # 正式纳入：原文字节计入本次范围额度
            self.total_used += len(payload)
            self.admitted += 1
            self._progress(f"纳入成员 {child_display}")

            if is_zip:
                self._handle_zip_member(payload, entry, child_chain, child_depth, child_display)
            else:
                self._handle_text_member(payload, entry, child_chain, child_depth, child_display)

    def _handle_zip_member(self, payload: bytes, entry, chain: list[int],
                           depth: int, display: str) -> None:
        # 副本先落盘（占额度，已在调用处累计）
        self._write_copy(chain, payload)
        if depth > self.max_depth:
            self._problem("not_entered",
                          f"depth: 内包位于第 {depth} 层，超过声明最大深度 {self.max_depth}",
                          chain, depth, entry.name, display)
            return
        try:
            inner = parse_archive_bytes(payload, path=f"<inner:{node_id_for(chain)}>")
        except ZipRejectedError as exc:
            # 内容无法按基础 ZIP 格式打开：单列，不递归、不伪称查过
            self._problem("bad_zip_stream", f"内包无法按基础 ZIP 格式打开: {exc}",
                          chain, depth, entry.name, display)
            return
        self._walk(inner, payload, chain=chain, depth=depth, display=display)

    def _handle_text_member(self, payload: bytes, entry, chain: list[int],
                            depth: int, display: str) -> None:
        node_id = node_id_for(chain)
        # 严格 UTF-8：任何非法字节序列都判非 UTF-8 文本，不做替换解码
        try:
            text = textscan.strict_decode(payload)
        except NotUtf8TextError as exc:
            self._problem("non_utf8_text", str(exc), chain, depth, entry.name, display)
            return
        copy_path = self._write_copy(chain, payload)
        index_set = textscan.build_trigram_index(text)
        index_path = self.nodes_dir / f"{node_id}.trigram.json"
        index_path.write_text(
            json.dumps(sorted(index_set), ensure_ascii=False), encoding="utf-8"
        )
        meta = PreparedText(
            node_id=node_id, chain=list(chain), depth=depth, name=entry.name,
            display_path=display, method=entry.method_name,
            crc32=f"{entry.crc32:08x}", expanded_bytes=len(payload),
            cp_count=len(text), copy_bytes=copy_path.stat().st_size,
            index_bytes=index_path.stat().st_size,
        )
        (self.nodes_dir / f"{node_id}.meta.json").write_text(
            json.dumps(asdict(meta), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        self.texts.append(meta)

    def _write_copy(self, chain: list[int], payload: bytes) -> Path:
        path = self.nodes_dir / f"{node_id_for(chain)}.bin"
        path.write_bytes(payload)
        self.copy_bytes_total += len(payload)
        return path
