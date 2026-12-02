"""严格 UTF-8 扫描、码点/字节映射、跨块匹配与三元组索引测试。"""
import pytest

from app import textscan
from app.textscan import (
    ChunkedTextScanner,
    NotUtf8TextError,
    build_trigram_index,
    index_could_contain,
    literal_match_ranges,
    streaming_strict_search,
    strict_decode,
    term_trigrams,
)


def test_strict_decode_rejects_invalid_utf8():
    with pytest.raises(NotUtf8TextError):
        strict_decode(b"ok\n\xff\xfe bad")
    # 合法文本正常
    assert strict_decode("你好 😀".encode("utf-8")) == "你好 😀"


def test_literal_match_is_case_sensitive_and_literal():
    text = "Abc abc ABC abab"
    hits = literal_match_ranges(text, "abc")
    # 仅小写命中一次（位置 4），区分大小写；不使用正则元语义
    assert [h.cp_start for h in hits] == [4]
    # 正则元字符按字面处理：a.c 只命中字面 "a.c"，不匹配 "aXc"
    assert [h.cp_start for h in literal_match_ranges("a.c aXc", "a.c")] == [0]


def test_overlapping_matches_are_all_returned():
    hits = literal_match_ranges("aaaa", "aa")
    assert [h.cp_start for h in hits] == [0, 1, 2]


def test_cp_to_byte_span_with_multibyte_and_emoji():
    text = "中😀ab"
    # 码点: 0=中(3字节) 1=😀(4字节) 2=a 3=b
    hits = literal_match_ranges(text, "ab")
    assert len(hits) == 1
    h = hits[0]
    assert (h.cp_start, h.cp_end) == (2, 4)
    assert (h.byte_start, h.byte_end) == (7, 9)
    # emoji 自身命中范围
    em = literal_match_ranges(text, "😀")[0]
    assert (em.cp_start, em.cp_end) == (1, 2)
    assert (em.byte_start, em.byte_end) == (3, 7)


def _all_splits(data: bytes, term: str):
    """在每一个可能的字节边界处切块，流式结果必须与整段一致。"""
    whole = literal_match_ranges(data.decode("utf-8"), term)
    expected = [(h.cp_start, h.cp_end, h.byte_start, h.byte_end) for h in whole]
    for cut in range(1, len(data)):
        chunks = [data[:cut], data[cut:]]
        got = streaming_strict_search(chunks, term)
        got_t = [(h.cp_start, h.cp_end, h.byte_start, h.byte_end) for h in got]
        assert got_t == expected, f"切块位置 {cut} 结果不一致"


def test_streaming_cross_chunk_ascii_term():
    data = ("x" * 10 + "CROSSCHUNK" + "y" * 10).encode("utf-8")
    _all_splits(data, "CROSSCHUNK")


def test_streaming_cross_chunk_multibyte_text():
    data = ("中文内容" * 30 + "MAGICWORD😀后缀").encode("utf-8")
    _all_splits(data, "MAGICWORD")


def test_streaming_short_terms_rescan_correctly():
    # 少于三个码点的词：1 码点与 2 码点都要在跨块时正确回扫
    data = ("ab😀cd" * 40).encode("utf-8")
    _all_splits(data, "😀")
    _all_splits(data, "ab")
    _all_splits(data, "d")


def test_streaming_rejects_non_utf8_across_chunks():
    scanner = ChunkedTextScanner("x")
    scanner.feed(b"good\n\xff")
    with pytest.raises(NotUtf8TextError):
        scanner.feed(b"\xfe rest")
        scanner.finish()


def test_trigram_index_only_filters_candidates():
    text = "the quick brown fox"
    idx = build_trigram_index(text)
    # 连续子串：三元组全部在索引中 -> 候选
    assert index_could_contain("quick", idx) is True
    # 三个码点分散出现（q,u,i 不连续）：至少有三元组缺失 -> 被筛掉
    assert index_could_contain("qxi", idx) is False
    # 词长不足三码点：无三元组可用，保守保留为候选
    assert index_could_contain("ab", idx) is True
    assert index_could_contain("q", idx) is True


def test_trigram_order_and_dedup():
    assert term_trigrams("aaaa") == ["aaa"]
    assert term_trigrams("abcde") == ["abc", "bcd", "cde"]


def test_index_candidate_must_still_pass_continuous_verification():
    # 索引命中但正文实际不连续的场景由 literal_match_ranges 兜底：
    # 构造包含全部三元组却不含整词的文本，索引放行而正文核验必须否决
    term = "abcde"
    # 三元组 abc/bcd/cde；分别放置但不连成 abcde
    text = "abc xxx bcd yyy cde"
    idx = build_trigram_index(text)
    assert index_could_contain(term, idx) is True
    assert literal_match_ranges(text, term) == []
