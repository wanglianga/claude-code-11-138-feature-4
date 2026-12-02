#!/usr/bin/env python3
"""端到端验证：对真实运行的 uvicorn 服务走完整 HTTP 流程，
并通过杀掉/重启进程验证 SQLite + 写前日志的持久恢复。

用法：
  python e2e/run_e2e.py
脚本会自行启动/停止服务（默认端口 8011，工作区 .e2e-data/workspace）。
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PYTHON = str(ROOT / "backend" / ".venv" / "bin" / "python")
PORT = int(os.environ.get("E2E_PORT", "8011"))
BASE = f"http://127.0.0.1:{PORT}"
WORKSPACE = ROOT / ".e2e-data" / "workspace"
STATIC = ROOT / "frontend" / "dist"

PASS, FAIL = 0, 0
TOKEN = None


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✅ {name}")
    else:
        FAIL += 1
        print(f"  ❌ {name} {detail}")


def call(method: str, path: str, body=None, expect: int | None = None):
    headers = {"Content-Type": "application/json"}
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode() or "{}")
            if expect is not None:
                check(f"{method} {path} -> {expect}", resp.status == expect)
            return payload
    except urllib.error.HTTPError as exc:
        payload = json.loads(exc.read().decode() or "{}")
        if expect is not None:
            check(f"{method} {path} -> {expect}", exc.code == expect,
                  f"实际 {exc.code}: {payload}")
        return {"_status": exc.code, **payload}


def wait_phase(job_id: str, phases: set[str], timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = call("GET", f"/api/jobs/{job_id}")
        if job["phase"] in phases:
            return job
        time.sleep(0.3)
    raise TimeoutError(f"作业未进入 {phases}，当前 {job['phase']}")


def start_server() -> subprocess.Popen:
    env = {
        **os.environ,
        "APP_WORKSPACE": str(WORKSPACE),
        "APP_STATIC_DIR": str(STATIC),
    }
    proc = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(PORT)],
        cwd=ROOT / "backend", env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    for _ in range(100):
        try:
            with urllib.request.urlopen(f"{BASE}/api/health", timeout=2) as r:
                if r.status == 200:
                    return proc
        except OSError:
            time.sleep(0.3)
    out = proc.stdout.read() if proc.stdout else ""
    proc.kill()
    raise RuntimeError(f"服务未启动：\n{out}")


def main() -> int:
    if WORKSPACE.exists():
        shutil.rmtree(WORKSPACE)
    WORKSPACE.mkdir(parents=True)

    print("== 1. 启动服务 ==")
    server = start_server()
    try:
        print("== 2. 登录与鉴权 ==")
        r = call("POST", "/api/auth/login", {"username": "demo", "password": "demo1234"}, 200)
        globals()["TOKEN"] = r["token"]
        call("GET", "/api/archives", expect=200)

        print("== 3. 静态前端托管 ==")
        with urllib.request.urlopen(BASE + "/", timeout=10) as resp:
            html = resp.read().decode()
        check("/ 返回前端页面", "<div id=\"root\">" in html and resp.status == 200)

        print("== 4. 样本生成与严格解析 ==")
        arc = call("POST", "/api/archives/register-sample?kind=standard", expect=200)
        check("常规样本解析出文件", arc["file_count"] >= 7)
        dups = [e for e in arc["entries"] if e["name"] == "dup.txt"]
        check("重名条目以序号区分", len(dups) == 2 and dups[0]["seq"] != dups[1]["seq"])
        methods = {e["method"] for e in arc["entries"] if not e["is_dir"]}
        check("含 stored 与 deflate", methods == {"stored", "deflate"})

        for kind in ("encrypted", "zip64", "bzip2", "multivolume"):
            call("POST", f"/api/samples/bad-archive?kind={kind}")
            r = call("POST", f"/api/archives/register-bad?kind={kind}", expect=422)
            check(f"坏样本 {kind} 被明确拒绝", r.get("rejected") is True)

        print("== 5. 隔离目标（大文件+两个待覆盖小文件）==")
        target = call("POST", "/api/samples/target", {"target_id": "e2e-target"}, 200)
        names = {n["rel_path"] for n in target["tree"]}
        check("含未改大文件", "big/unchanged.bin" in names)
        check("含两个待覆盖小文件", {"cfg/a.ini", "cfg/b.ini"} <= names)
        target_root = WORKSPACE / "targets" / "e2e-target"
        big_before = (target_root / "big/unchanged.bin").read_bytes()
        a_before = (target_root / "cfg/a.ini").read_bytes()
        b_before = (target_root / "cfg/b.ini").read_bytes()

        print("== 6. 建作业、整份映射校验、暂存 ==")
        job = call("POST", "/api/jobs",
                   {"archive_id": arc["archive_id"], "target_id": "e2e-target"}, 200)
        jid = job["id"]
        seen, decisions = {}, {}
        for e in arc["entries"]:
            if e["is_dir"]:
                continue
            c = seen.get(e["name"], 0)
            seen[e["name"]] = c + 1
            decisions[str(e["seq"])] = (
                {"action": "overwrite"} if c == 0
                else {"action": "rename", "rename_to": f"renamed/dup-{e['seq']}.txt"}
            )
        job = call("POST", f"/api/jobs/{jid}/plan",
                   {"selected_seqs": [e["seq"] for e in arc["entries"]],
                    "decisions": decisions}, 200)
        check("整份映射校验通过", job["plan_json"]["valid"], str(job["plan_json"].get("errors")))
        call("POST", f"/api/jobs/{jid}/stage", expect=200)
        job = wait_phase(jid, {"staged", "failed", "cancelled"})
        check("暂存完成且 CRC/实际输出量核验通过", job["phase"] == "staged", job["phase"])

        print("== 7. 故障注入：首次覆盖后中断，核回滚与复制字节 ==")
        call("POST", f"/api/jobs/{jid}/fail-inject", {"after": 7, "fail_recovery": True}, 200)
        call("POST", f"/api/jobs/{jid}/commit", expect=200)
        job = wait_phase(jid, {"needs_manual_recovery", "rolled_back", "committed", "failed"})
        check("恢复本身失败 -> 待人工恢复（不假报回滚）",
              job["phase"] == "needs_manual_recovery", job["phase"])
        backups = list((WORKSPACE / "jobs" / jid / "backup").iterdir())
        check("备份被保留", len(backups) >= 1)
        check("待恢复状态记录了保留字节",
              (job["progress_json"].get("backup_bytes_kept") or 0) > 0)

        print("== 8. 杀掉进程并重启，验证持久状态 ==")
        server.send_signal(signal.SIGTERM)
        server.wait(timeout=20)
        server = start_server()
        # 进程重启后内存会话失效，重新登录获取新令牌（作业持久状态不受影响）
        r = call("POST", "/api/auth/login", {"username": "demo", "password": "demo1234"}, 200)
        globals()["TOKEN"] = r["token"]
        job = call("GET", f"/api/jobs/{jid}")
        check("重启后仍是待人工恢复", job["phase"] == "needs_manual_recovery", job["phase"])
        # 恢复失败时目标可能停在中间态，但备份必须完好保留原始内容，等待重试恢复
        check("备份完好保留 a.ini 原始内容",
              backups[0].read_bytes() == a_before)

        print("== 9. 解除注入、重试恢复成功 ==")
        job = call("POST", f"/api/jobs/{jid}/recover", expect=200)
        check("重试恢复到已回滚", job["phase"] == "rolled_back", job["phase"])
        check("a.ini 原内容可恢复", (target_root / "cfg/a.ini").read_bytes() == a_before)
        check("b.ini 从未被改动", (target_root / "cfg/b.ini").read_bytes() == b_before)
        check("未改大文件原样保留", (target_root / "big/unchanged.bin").read_bytes() == big_before)
        check("新建目录已撤销", not (target_root / "docs").exists())

        print("== 10. 重新暂存、正式提交、按清单核验实际目标 ==")
        call("POST", f"/api/jobs/{jid}/stage", expect=200)
        wait_phase(jid, {"staged", "failed"})
        call("POST", f"/api/jobs/{jid}/commit", expect=200)
        job = wait_phase(jid, {"committed", "failed", "rolled_back"})
        check("正式提交成功", job["phase"] == "committed", job["phase"])
        verify = call("GET", f"/api/jobs/{jid}/verify", expect=200)
        check("清单全部核验通过（存在/非链接/大小/CRC）", verify["all_ok"])
        check("核验条目数与暂存一致",
              len(verify["checks"]) == job["progress_json"]["total"])
        check("大文件仍未被触碰",
              (target_root / "big/unchanged.bin").read_bytes() == big_before)
        check("重名条目改名落位", (target_root / "renamed" / "dup-4.txt").is_file())

        print("== 11. 重复提交不产生第二份覆盖 ==")
        r = call("POST", f"/api/jobs/{jid}/commit", expect=409)
        check("重复提交被拒绝", r.get("error") == "job_conflict")

        print("== 12. 取消请求只登记不给假终态 ==")
        arc2 = call("POST", "/api/archives/register-sample?kind=standard", expect=200)
        t2 = call("POST", "/api/samples/target", {"target_id": "e2e-target-2"}, 200)
        job2 = call("POST", "/api/jobs",
                    {"archive_id": arc2["archive_id"], "target_id": "e2e-target-2"}, 200)
        call("POST", f"/api/jobs/{job2['id']}/plan",
             {"selected_seqs": [e["seq"] for e in arc2["entries"]], "decisions": decisions}, 200)
        call("POST", f"/api/jobs/{job2['id']}/cancel", expect=200)
        j2 = call("GET", f"/api/jobs/{job2['id']}")
        check("取消请求已持久登记", j2["cancel_requested"] is True)

        print("== 13. 嵌套内容查找：同名 notes、跨块词、emoji、坏内包、连续查询 ==")
        call("POST", "/api/samples/nested-search", expect=200)
        # 上传登记嵌套样本（根与内包都有 notes.txt）
        nested_path = WORKSPACE / "samples" / "sample-nested-search.zip"
        with open(nested_path, "rb") as fh:
            boundary = "----e2eboundary"
            body = (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"nested.zip\"\r\nContent-Type: application/zip\r\n\r\n"
            ).encode() + fh.read() + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            BASE + "/api/archives/upload", data=body, method="POST",
            headers={**{"Content-Type": f"multipart/form-data; boundary={boundary}",
                        "Authorization": f"Bearer {TOKEN}"}},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            nested_arc = json.loads(resp.read().decode())
        check("嵌套样本登记成功", nested_arc["file_count"] >= 8)

        sess = call("POST", "/api/search/sessions", {
            "archive_id": nested_arc["archive_id"], "max_depth": 3,
            "max_item_bytes": 8 * 1024 * 1024, "max_total_bytes": 32 * 1024 * 1024,
        }, 200)
        sid = sess["id"]

        def wait_search(session_id, timeout=30):
            deadline = time.time() + timeout
            while time.time() < deadline:
                s = call("GET", f"/api/search/sessions/{session_id}")
                if s["status"] in ("prepared", "limit_reached", "cancelled", "failed"):
                    return s
                time.sleep(0.2)
            raise TimeoutError("查找会话准备超时")

        sess = wait_search(sid)
        check("会话准备完成", sess["status"] == "prepared", sess["status"])
        prep = sess["prep_report_json"]
        check("首次准备量被明示（原文字节/副本/索引）",
              prep["range_bytes_used"] > 0 and prep["copy_bytes_total"] > 0
              and prep["index_bytes_total"] > 0)
        cats = {p["category"] for p in prep["problems"]}
        check("坏压缩流/非UTF-8/非法路径/不参与 分类齐全",
              {"bad_zip_stream", "non_utf8_text", "unsafe_path", "not_eligible"} <= cats)
        notes_chains = {tuple(t["chain"]) for t in prep["prepared_texts"]
                        if t["name"] == "notes.txt"}
        check("根与内包同名 notes.txt 是不同序号链",
              (1,) in notes_chains and (2, 1) in notes_chains)
        deep = [t for t in prep["prepared_texts"] if t["name"] == "deep/notes.txt"]
        check("损坏内包不影响兄弟 deep 文本准备", len(deep) == 1)

        # 连续查询：第一次与后续的解码/索引成本分开核算
        q1 = call("POST", f"/api/search/sessions/{sid}/queries",
                  {"term": "MAGICWORD"}, 200)["report_json"]
        check("共享词命中根层与内包同名 notes",
              {tuple(h["chain"]) for h in q1["hits"]} >= {(1,), (2, 1)})
        check("完整覆盖时未查清单为空", q1["not_searched"] == [])
        q_rare = call("POST", f"/api/search/sessions/{sid}/queries",
                      {"term": "the-quote-you-remember"}, 200)["report_json"]
        check("换词后只解码候选（解码量下降）",
              q_rare["decoded_bytes"] < q1["decoded_bytes"])
        check("每次查询都读取索引并单独计字节", q_rare["index_bytes_read"] > 0)
        check("区分大小写：小写词无命中",
              call("POST", f"/api/search/sessions/{sid}/queries",
                   {"term": "magicword"}, 200)["report_json"]["hits"] == [])

        # 跨解码块关键词与 emoji 双口径范围
        q_cross = call("POST", f"/api/search/sessions/{sid}/queries",
                       {"term": "CROSSCHUNK"}, 200)["report_json"]
        check("跨 64KiB 块关键词命中两处", len(q_cross["hits"]) == 2)
        first = q_cross["hits"][0]
        check("跨块命中按字节映射准确", first["byte_start"] == 65531
              and first["byte_end"] == 65541)
        q_emoji = call("POST", f"/api/search/sessions/{sid}/queries",
                       {"term": "😀"}, 200)["report_json"]
        check("emoji 词可查且字节范围宽于码点范围",
              all((h["byte_end"] - h["byte_start"]) > (h["cp_end"] - h["cp_start"])
                  for h in q_emoji["hits"]))
        # 短词（<3 码点）正确回扫
        q_short = call("POST", f"/api/search/sessions/{sid}/queries",
                       {"term": "ab"}, 200)["report_json"]
        check("少于三码点的词正常返回（不报错）", "hits" in q_short)

        # 点击命中：按成员链重开真实原文窗口
        hit = q1["hits"][0]
        win = call("POST", f"/api/search/sessions/{sid}/window",
                   {"chain": hit["chain"], "cp_start": hit["cp_start"],
                    "cp_end": hit["cp_end"]}, 200)
        check("原文窗口命中文本一致", win["hit"]["matched"] == "MAGICWORD")
        check("窗口字节范围不越界",
              0 <= win["window"]["byte_start"] <= win["hit"]["byte_start"]
              and win["window"]["byte_end"] <= win["text_byte_length"])

        # 源包更换：旧结果保留但开窗被拒
        arc_path = WORKSPACE / "archives" / f"{nested_arc['archive_id']}.zip"
        original_bytes = arc_path.read_bytes()
        try:
            arc_path.write_bytes(b"PK" + b"\x00" * 60)
            r = call("POST", f"/api/search/sessions/{sid}/window",
                     {"chain": hit["chain"], "cp_start": hit["cp_start"],
                      "cp_end": hit["cp_end"]}, 409)
            check("源包更换后拒绝跳入新同名成员", r.get("error") == "source_changed")
            src = call("GET", f"/api/search/sessions/{sid}/source")
            check("源状态接口标记不一致", src["source_matches"] is False)
        finally:
            arc_path.write_bytes(original_bytes)

        # 导出清单含源链与配额口径
        exported = call("GET", f"/api/search/sessions/{sid}/export", 200)
        check("导出含配额口径", "quota_basis" in exported and "quota" in exported)
        check("导出命中含源序号链",
              all("source_chain" in h for h in exported["queries"][0]["hits"]))
        check("导出含未纳入/故障清单", len(exported["problems"]) >= 4)

        # 取消留下明确覆盖边界：深度 0 + 立即取消的会话
        s2 = call("POST", "/api/search/sessions", {
            "archive_id": nested_arc["archive_id"], "max_depth": 0,
            "max_item_bytes": 8 * 1024 * 1024, "max_total_bytes": 32 * 1024 * 1024,
        }, 200)
        call("POST", f"/api/search/sessions/{s2['id']}/cancel", 200)
        s2 = wait_search(s2["id"])
        check("取消后给出覆盖边界",
              s2["status"] in ("cancelled", "prepared")
              and bool(s2["prep_report_json"].get("coverage_boundary")))

        # 到限未进入子包单列，不伪称全包已查
        s3 = call("POST", "/api/search/sessions", {
            "archive_id": nested_arc["archive_id"], "max_depth": 3,
            "max_item_bytes": 8 * 1024 * 1024, "max_total_bytes": 2048,
        }, 200)
        s3 = wait_search(s3["id"])
        not_entered = [p for p in s3["prep_report_json"]["problems"]
                       if p["category"] == "not_entered"]
        check("到限未进入成员被单列", s3["status"] == "limit_reached" and not_entered)
    finally:
        server.send_signal(signal.SIGTERM)
        try:
            server.wait(timeout=20)
        except subprocess.TimeoutExpired:
            server.kill()

    print(f"\n结果：通过 {PASS} 项，失败 {FAIL} 项")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
