"""严格 UTF-8 文本扫描与码点三元组索引。

查找口径（题目硬性要求）：
- 仅对 .txt / .md 文本做**严格 UTF-8** 解码，任何非法字节序列都判为非 UTF-8 文本，
  绝不做宽松替换（errors 只用 strict）；
- 区分大小写的**字面**子串查找，直接使用 str.find 逐次推进，不借用任何正则扩展；
- 命中范围先按 Unicode 码点给出，再映射回源字节（按 UTF-8 编码长度累计），
  emoji 等多字节字符前后的范围必须准确；
- 分块解码时关键词可能跨过块边界，本模块保留至多 len(term)-1 个码点的后缀做回扫，
  因此少于三个码点的词也能正确命中；
- 码点三元组索引只能用来筛“可能包含”的候选，最终必须在连续正文上逐字核验，
  三个码点分别出现但不连续不会被当成子串。
"""
from __future__ import annotations

import codecs
from dataclasses import dataclass

# 与暂存模块一致的分块大小
CHUNK = 64 * 1024


class NotUtf8TextError(ValueError):
    """文本字节不是严格合法的 UTF-8。"""


@dataclass(frozen=True)
class LiteralHit:
    cp_start: int       # 起始码点偏移（含）
    cp_end: int         # 结束码点偏移（不含）
    byte_start: int     # 起始源字节偏移（含）
    byte_end: int       # 结束源字节偏移（不含）


def strict_decode(data: bytes) -> str:
    """整段严格 UTF-8 解码；非法序列抛 NotUtf8TextError。"""
    try:
        return data.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise NotUtf8TextError(f"非 UTF-8 文本: {exc}") from exc


def cp_to_byte_span(text: str, cp_start: int, cp_end: int) -> tuple[int, int]:
    """把码点区间 [cp_start, cp_end) 映射成 UTF-8 源字节区间。"""
    byte_start = len(text[:cp_start].encode("utf-8"))
    byte_end = byte_start + len(text[cp_start:cp_end].encode("utf-8"))
    return byte_start, byte_end


def literal_match_ranges(text: str, term: str) -> list[LiteralHit]:
    """在连续正文上做区分大小写的字面子串查找，返回全部命中（含重叠命中）。

    这是查询的最终核验步骤：只认连续码点序列，分散出现不算命中。
    """
    if not term:
        raise ValueError("查找词不能为空")
    hits: list[LiteralHit] = []
    pos = 0
    while True:
        found = text.find(term, pos)
        if found < 0:
            break
        cp_end = found + len(term)
        byte_start, byte_end = cp_to_byte_span(text, found, cp_end)
        hits.append(LiteralHit(found, cp_end, byte_start, byte_end))
        # 从下一个码点继续，保留重叠命中
        pos = found + 1
    return hits


def split_utf8_boundary(buf: bytes) -> tuple[bytes, bytes]:
    """把缓冲拆成 (完整 UTF-8 序列前缀, 末尾不完整序列)。

    非法序列（如孤立续字节）不在这里判断，整段交给严格解码器报错。
    """
    n = len(buf)
    if n == 0:
        return b"", b""
    i = n - 1
    while i >= 0 and 0x80 <= buf[i] <= 0xBF:
        i -= 1
    if i < 0:
        # 整个缓冲都是续字节，必然非法，交给解码器报错
        return buf, b""
    lead = buf[i]
    if lead < 0x80 or lead < 0xC0:
        # ASCII 或孤立首字节（非法）：整段送解码器
        return buf, b""
    expected = 2 if lead < 0xE0 else 3 if lead < 0xF0 else 4
    if n - i >= expected:
        return buf, b""
    return buf[:i], buf[i:]


class ChunkedTextScanner:
    """流式严格 UTF-8 扫描器：分块解码并支持跨块字面子串匹配。

    用法（顺序展开、流式查找策略）：
        scanner = ChunkedTextScanner(term)
        for chunk in byte_chunks:
            scanner.feed(chunk)
        scanner.finish()
        hits = scanner.hits
    命中码点/字节偏移相对于整个成员的源字节流。
    """

    def __init__(self, term: str | None = None):
        self._decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        self._held = b""
        self.term = term
        self._carry = ""                    # 上一块后缀，长度 <= len(term)-1
        self._carry_cp_start = 0
        self._carry_byte_start = 0
        self.cp_count = 0                   # 已解码码点总数
        self.bytes_consumed = 0             # 已组成完整字符的源字节数
        self.hits: list[LiteralHit] = []

    def feed(self, chunk: bytes) -> None:
        raw = self._held + chunk
        complete, self._held = split_utf8_boundary(raw)
        try:
            text = self._decoder.decode(complete, final=False)
        except UnicodeDecodeError as exc:
            raise NotUtf8TextError(f"非 UTF-8 文本: {exc}") from exc
        if text:
            self._ingest(text)
        self.bytes_consumed += len(complete)

    def finish(self) -> None:
        try:
            tail = self._decoder.decode(self._held, final=True)
        except UnicodeDecodeError as exc:
            raise NotUtf8TextError(f"非 UTF-8 文本: {exc}") from exc
        if tail:
            self._ingest(tail)
            self.bytes_consumed += len(self._held)
        self._held = b""

    def _ingest(self, text: str) -> None:
        if self.term is not None and self.term != "":
            term = self.term
            if self._carry:
                buf = self._carry + text
                buf_cp_start = self._carry_cp_start
                buf_byte_start = self._carry_byte_start
            else:
                buf = text
                buf_cp_start = self.cp_count
                buf_byte_start = self.bytes_consumed
            pos = 0
            term_len = len(term)
            term_byte_len = len(term.encode("utf-8"))
            while True:
                found = buf.find(term, pos)
                if found < 0:
                    break
                cp_start = buf_cp_start + found
                cp_end = cp_start + term_len
                byte_start = buf_byte_start + len(buf[:found].encode("utf-8"))
                self.hits.append(
                    LiteralHit(cp_start, cp_end, byte_start, byte_start + term_byte_len)
                )
                pos = found + 1
            # 保留后缀供下一块回扫；carry 放不下完整词，不会产生重复命中
            keep = min(term_len - 1, len(buf))
            if keep > 0:
                self._carry = buf[-keep:]
                self._carry_cp_start = buf_cp_start + len(buf) - keep
                self._carry_byte_start = (
                    buf_byte_start + len(buf[: len(buf) - keep].encode("utf-8"))
                )
            else:
                self._carry = ""
        self.cp_count += len(text)


def streaming_strict_search(chunks, term: str) -> list[LiteralHit]:
    """顺序流式查找：不保存正文，只靠分块解码 + 后缀回扫得到命中。"""
    scanner = ChunkedTextScanner(term)
    for chunk in chunks:
        scanner.feed(chunk)
    scanner.finish()
    return scanner.hits


# ---------------- 码点三元组索引 ----------------

def build_trigram_index(text: str) -> frozenset[str]:
    """正文的全部码点三元组集合（按码点滑动，不按字节）。"""
    if len(text) < 3:
        return frozenset()
    return frozenset(text[i:i + 3] for i in range(len(text) - 2))


def term_trigrams(term: str) -> list[str]:
    """查找词包含的去重三元组（保持出现次序）。"""
    seen: set[str] = set()
    out: list[str] = []
    for i in range(max(0, len(term) - 2)):
        tri = term[i:i + 3]
        if tri not in seen:
            seen.add(tri)
            out.append(tri)
    return out


def index_could_contain(term: str, index_set: frozenset[str]) -> bool:
    """三元组索引候选筛选：只回答“可能包含”，不能替代连续正文核验。

    词长不足三码点时没有可用三元组，一律视为候选（交给正文核验）。
    """
    tris = term_trigrams(term)
    if not tris:
        return True
    return all(t in index_set for t in tris)
