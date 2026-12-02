"""样本生成：可复现地生成测试 ZIP 与隔离目标样本。

所有素材都生成在应用受管工作区内，不触碰应用外路径。
"""
from __future__ import annotations

import io
import struct
import zipfile
from pathlib import Path

from .paths import validate_rel_path

BIG_SIZE = 2 * 1024 * 1024  # 目标里“未改的大文件” 2 MiB
SMALL_SIZE = 256


def _add(zf: zipfile.ZipFile, name: str, data: bytes, method: int) -> None:
    info = zipfile.ZipInfo(name)
    info.compress_type = method
    zf.writestr(info, data)


def _content(seed: str, size: int) -> bytes:
    # 确定性内容，便于核对恢复后的字节一致性
    base = seed.encode("utf-8")
    reps = size // len(base) + 1
    return (base * reps)[:size]


def build_sample_zip(path: Path, kind: str = "standard") -> dict:
    """生成样本 ZIP。kind:
    standard  - 常规：stored + deflate、重名条目、目录、深层文件
    collision - 含仅大小写不同/归一化碰撞的条目
    unsafe    - 含危险路径（绝对路径、..、反斜杠、保留设备名、末尾点）
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    meta = {"kind": kind, "entries": []}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if kind == "standard":
            _add(zf, "docs/readme.txt", _content("readme", 400), zipfile.ZIP_DEFLATED)
            _add(zf, "docs/notes.txt", _content("notes", 300), zipfile.ZIP_STORED)
            # 重名成员：用序号区分，文件名不是唯一身份
            _add(zf, "dup.txt", _content("dup-one", 128), zipfile.ZIP_DEFLATED)
            _add(zf, "dup.txt", _content("dup-two", 128), zipfile.ZIP_STORED)
            zf.writestr("data/", b"")
            _add(zf, "data/nested/deep.bin", _content("deep", 2048), zipfile.ZIP_DEFLATED)
            _add(zf, "keep-big.bin", _content("big-in-archive", 512), zipfile.ZIP_STORED)
            # 两个待覆盖小文件在目标侧准备，这里放同名新版本
            _add(zf, "cfg/a.ini", _content("a-new", SMALL_SIZE), zipfile.ZIP_DEFLATED)
            _add(zf, "cfg/b.ini", _content("b-new", SMALL_SIZE), zipfile.ZIP_DEFLATED)
        elif kind == "collision":
            _add(zf, "Report.txt", _content("upper", 64), zipfile.ZIP_DEFLATED)
            _add(zf, "report.txt", _content("lower", 64), zipfile.ZIP_DEFLATED)
            _add(zf, "Dir/File.txt", _content("dirfile", 64), zipfile.ZIP_DEFLATED)
            # 文件与其后代冲突：先放文件 dir，再放 dir/child
            _add(zf, "dir", _content("iamfile", 32), zipfile.ZIP_STORED)
            _add(zf, "dir/child.txt", _content("child", 32), zipfile.ZIP_DEFLATED)
        elif kind == "unsafe":
            # 手工写危险名字，绕过 zipfile 的 name 清洗（zipfile 本身允许斜杠等）
            zf.writestr("safe.txt", _content("safe", 32))
            for bad in ("/absolute.txt", "../escape.txt", "back\\slash.txt",
                        "NUL.dat", "trailingdot.", "trailspace ", "con/out.txt"):
                info = zipfile.ZipInfo(bad)
                zf.writestr(info, _content("bad", 16))
        else:
            raise ValueError(f"未知样本类型: {kind}")

    with zipfile.ZipFile(path) as zf:
        meta["entries"] = [
            {"name": i.filename, "method": i.compress_type,
             "size": i.file_size, "crc": f"{i.CRC:08x}"}
            for i in zf.infolist()
        ]
    return meta


def build_bad_zip(path: Path, kind: str) -> None:
    """生成必须被明确拒绝的归档。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "encrypted":
        # 手工构造带加密标志位的本地/中央头较繁琐，改用 zipfile + 位标志改写
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("secret.txt", _content("secret", 64))
        raw = bytearray(buf.getvalue())
        # 中央目录头与本地头的通用位标志偏移分别 +8 / +6，置加密位 0x1
        for sig in (b"PK\x01\x02", b"PK\x03\x04"):
            idx = raw.find(sig)
            flag_off = idx + (8 if sig == b"PK\x01\x02" else 6)
            raw[flag_off] |= 0x01
        path.write_bytes(bytes(raw))
    elif kind == "zip64":
        # 带 ZIP64 定位器即应被拒绝
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("x.txt", _content("x", 16))
        raw = bytearray(buf.getvalue())
        eocd = raw.rfind(b"PK\x05\x06")
        locator = b"PK\x06\x07" + struct.pack("<I", 0) + struct.pack("<II", 0, 1)
        raw[eocd:eocd] = locator
        path.write_bytes(bytes(raw))
    elif kind == "bzip2":
        # 压缩方式 12 (bzip2) 不受支持：写 deflate 数据但把方法字段改成 12
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("m.txt", _content("m", 32))
        raw = bytearray(buf.getvalue())
        for sig, method_off in ((b"PK\x01\x02", 10), (b"PK\x03\x04", 8)):
            idx = raw.find(sig)
            raw[idx + method_off:idx + method_off + 2] = struct.pack("<H", 12)
        path.write_bytes(bytes(raw))
    elif kind == "multivolume":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("v.txt", _content("v", 16))
        raw = bytearray(buf.getvalue())
        eocd = raw.rfind(b"PK\x05\x06")
        raw[eocd + 4:eocd + 6] = struct.pack("<H", 1)   # 当前磁盘号
        raw[eocd + 6:eocd + 8] = struct.pack("<H", 1)   # 中央目录所在磁盘
        path.write_bytes(bytes(raw))
    elif kind == "crc-tampered":
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("c.txt", _content("c", 64))
        raw = bytearray(buf.getvalue())
        idx = raw.find(b"PK\x01\x02")
        raw[idx + 16:idx + 20] = struct.pack("<I", 0xDEADBEEF)  # 篡改中央目录 CRC
        path.write_bytes(bytes(raw))
    else:
        raise ValueError(f"未知坏样本类型: {kind}")


def _zip_bytes(files: dict[str, bytes],
               methods: dict[str, int] | None = None) -> bytes:
    """在内存里构造一个 ZIP 字节，files: 名称 -> 内容。"""
    buf = io.BytesIO()
    methods = methods or {}
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            info = zipfile.ZipInfo(name)
            info.compress_type = methods.get(name, zipfile.ZIP_DEFLATED)
            zf.writestr(info, data)
    return buf.getvalue()


def build_nested_search_zip(path: Path) -> dict:
    """生成嵌套内容查找样本。

    结构（外层为 A.zip）：
      notes.txt                 根层 notes，含关键词与 emoji
      inner/notes.zip           内包，里面也有 notes.txt（同名但来源完全不同）
      inner/deep.zip            二层内包，含跨 64KiB 解码块的关键词
      inner/broken.zip          损坏内包（CRC 篡改），须单列故障且不影响兄弟结果
      binary/nonutf8.txt        非 UTF-8 文本（非法字节序列）
      unsafe/bad\\name.txt       含反斜杠的非法路径成员
      plain/readme.md           Markdown 文本
      data/blob.bin             非 txt/md/zip，不参与查找
    """
    path.parent.mkdir(parents=True, exist_ok=True)

    # 1) 最内层 deep.zip：关键词跨过 64KiB 解码块边界
    chunk = textscan_sample_chunk()
    deep_files = {
        "deep/notes.txt": chunk,
        "deep/only-here.md": "深层 Markdown：关键词 MAGICWORD 只出现在这里。\n".encode("utf-8"),
    }
    deep_zip = _zip_bytes(deep_files)

    # 2) 内层 notes.zip：同名 notes.txt，内容与根层不同
    inner_notes = (
        "这是内包 inner/notes.zip 里的 notes.txt。\n"
        "内层专属句子：inner-only-phrase 藏在这里。\n"
        "emoji 测试：😀 前面有词 MAGICWORD，后面也有词 MAGICWORD。\n"
    ).encode("utf-8")
    notes_zip = _zip_bytes({
        "notes.txt": inner_notes,
        "side.md": "# 内包侧栏\n".encode("utf-8"),
    })

    # 3) 损坏内包：先造好再篡改中央目录 CRC
    broken_good = _zip_bytes({"broken-inside.txt": b"will be corrupted\n"})
    broken_zip = bytearray(broken_good)
    idx = broken_zip.find(b"PK\x01\x02")
    broken_zip[idx + 16:idx + 20] = struct.pack("<I", 0xDEADBEEF)
    broken_zip = bytes(broken_zip)

    # 4) 根层 notes.txt：与内包同名但内容不同
    root_notes = (
        "根层 notes.txt（外包直接成员）。\n"
        "用户记得的那句话：the-quote-you-remember 就在这里。\n"
        "共享关键词 MAGICWORD 在根层出现一次。\n"
        "多字节边界：中文与 emoji 😲 相邻 MAGICWORD 结束。\n"
    ).encode("utf-8")

    non_utf8 = b"header line\n\xff\xfe\xc0\x80 invalid utf8 bytes here\n"
    outer_files = {
        "notes.txt": root_notes,
        "inner/notes.zip": notes_zip,
        "inner/deep.zip": deep_zip,
        "inner/broken.zip": broken_zip,
        "binary/nonutf8.txt": non_utf8,
        "unsafe/bad\\name.txt": b"unsafe path member\n",
        "plain/readme.md": "# 外层说明\nMAGICWORD 也在 markdown 里。\n".encode("utf-8"),
        "data/blob.bin": bytes(range(256)) * 4,
    }
    outer = _zip_bytes(outer_files, methods={
        "notes.txt": zipfile.ZIP_STORED,
        "inner/notes.zip": zipfile.ZIP_STORED,
    })
    path.write_bytes(outer)

    return {
        "kind": "nested-search",
        "outer_entries": list(outer_files.keys()),
        "known_terms": {
            "root_only": "the-quote-you-remember",
            "inner_only": "inner-only-phrase",
            "shared": "MAGICWORD",
            "deep_cross_chunk": "CROSSCHUNK",
        },
    }


def textscan_sample_chunk() -> bytes:
    """构造跨 64KiB 解码块边界命中的文本：目标词 CROSSCHUNK 被块边界切开。

    前缀用单字节 ASCII 填充，保证块边界位置精确且不切断多字节字符；
    词从 block-5 开始，块边界正好切在 CROSS|CHUNK 之间。
    """
    block = 64 * 1024
    term = "CROSSCHUNK".encode("utf-8")      # 10 个 ASCII 字节
    body = bytearray()
    body += b"a" * (block - 5)
    body += term                              # 占 block-5 .. block+5，跨块边界
    body += "后缀，多字节内容 😲 继续填充。\n".encode("utf-8")
    # 补齐到下一个块边界，再放一个完全落在边界另一侧的命中
    body += b" " * (block - (len(body) % block))
    body += "再次出现 CROSSCHUNK 关键词。\n".encode("utf-8")
    return bytes(body)


def build_target_sample(root: Path) -> dict:
    """隔离目标：未改的大文件 + 两个待覆盖小文件 + 普通目录。"""
    root.mkdir(parents=True, exist_ok=True)
    layout = {
        "big/unchanged.bin": BIG_SIZE,
        "cfg/a.ini": SMALL_SIZE,
        "cfg/b.ini": SMALL_SIZE,
        "old/only-here.txt": 128,
    }
    for rel, size in layout.items():
        validate_rel_path(rel)
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(_content(f"target::{rel}", size))
    return {"root": str(root), "files": layout,
            "big_size": BIG_SIZE, "small_size": SMALL_SIZE}
