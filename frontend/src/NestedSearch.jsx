import React, { useCallback, useEffect, useRef, useState } from "react";
import { api } from "./api.js";

const PREP_TERMINAL = new Set(["prepared", "limit_reached", "cancelled", "failed"]);
const PROBLEM_LABELS = {
  bad_zip_stream: "坏压缩流/内包无法打开",
  unsafe_path: "非法路径",
  non_utf8_text: "非 UTF-8 文本",
  not_entered: "到限/未进入",
  not_eligible: "不参与查找的成员",
};

function chainText(chain) {
  return `[0${chain.length ? "-" + chain.join("-") : ""}]`;
}

export default function NestedSearch({ archives, showNotice }) {
  const [archiveId, setArchiveId] = useState("");
  const [quota, setQuota] = useState({
    max_depth: 3,
    max_item_bytes: 8 * 1024 * 1024,
    max_total_bytes: 32 * 1024 * 1024,
  });
  const [sessions, setSessions] = useState([]);
  const [sessionId, setSessionId] = useState("");
  const [session, setSession] = useState(null);
  const [term, setTerm] = useState("");
  const [queries, setQueries] = useState([]);
  const [sourceInfo, setSourceInfo] = useState(null);
  const [windowData, setWindowData] = useState(null);
  const pollRef = useRef(null);

  const refreshSessions = useCallback(async () => {
    setSessions(await api.searchSessions());
  }, []);

  useEffect(() => {
    refreshSessions().catch(() => {});
  }, [refreshSessions]);

  const refreshSession = useCallback(async (id) => {
    const s = await api.searchSession(id);
    setSession(s);
    return s;
  }, []);

  // 准备轮询
  useEffect(() => {
    if (!sessionId) return undefined;
    let stopped = false;
    const tick = async () => {
      try {
        const s = await refreshSession(sessionId);
        if (!stopped && !PREP_TERMINAL.has(s.status)) {
          pollRef.current = setTimeout(tick, 800);
        } else if (!stopped) {
          setQueries(await api.searchQueries(sessionId));
          setSourceInfo(await api.searchSource(sessionId));
          refreshSessions();
        }
      } catch (e) {
        showNotice("error", e.message);
      }
    };
    tick();
    return () => {
      stopped = true;
      if (pollRef.current) clearTimeout(pollRef.current);
    };
  }, [sessionId, refreshSession, refreshSessions, showNotice]);

  async function makeNestedSample() {
    try {
      await api.sampleNested();
      showNotice("success", "嵌套查找样本已生成（根/内包同名 notes、跨块词、emoji、坏内包）");
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function createSession() {
    if (!archiveId) return showNotice("error", "请先选择一个已登记归档");
    try {
      const s = await api.createSearchSession({ archive_id: archiveId, ...quota });
      setSessionId(s.id);
      setSession(s);
      setQueries([]);
      setWindowData(null);
      showNotice("info", "准备已开始：递归展开并缓存已验证正文与三元组索引");
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function cancelPrep() {
    try {
      await api.cancelSearchSession(sessionId);
      showNotice("warn", "取消请求已登记，将在成员边界停止并留下覆盖边界");
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function runQuery() {
    if (!term) return showNotice("error", "请输入查找词");
    try {
      await api.runSearchQuery(sessionId, term);
      setQueries(await api.searchQueries(sessionId));
      setSourceInfo(await api.searchSource(sessionId));
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  async function openWindow(hit) {
    try {
      const w = await api.openHitWindow(sessionId, {
        chain: hit.chain, cp_start: hit.cp_start, cp_end: hit.cp_end,
      });
      setWindowData(w);
    } catch (e) {
      if (e.status === 409) {
        setSourceInfo(await api.searchSource(sessionId));
        showNotice("error", "源包已更换：旧命中只能作为旧包记录，不能跳入新同名成员");
      } else {
        showNotice("error", e.message);
      }
    }
  }

  async function exportManifest() {
    try {
      const data = await api.exportSearch(sessionId);
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `search-${sessionId}-export.json`;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      showNotice("error", e.message);
    }
  }

  const prep = session?.prep_report_json || {};
  const preparing = session && !PREP_TERMINAL.has(session.status);
  const canQuery = session && PREP_TERMINAL.has(session.status) && session.status !== "failed";

  return (
    <section className="card">
      <h2><span className="step-no">🔎</span>嵌套内容查找（只递归可打开的 .zip，严格 UTF-8 字面匹配）</h2>

      <div className="row">
        <button className="small" onClick={makeNestedSample}>生成嵌套查找样本 ZIP</button>
        <span className="muted small-text">生成后到第 1 步上传/登记，或选择已登记归档</span>
      </div>

      <div className="row" style={{ marginTop: 10 }}>
        <select value={archiveId} onChange={(e) => setArchiveId(e.target.value)}>
          <option value="">— 选择归档（外包，深度 0）—</option>
          {archives.filter((a) => !a.rejected).map((a) => (
            <option key={a.archive_id} value={a.archive_id}>
              {a.filename} ({a.archive_id})
            </option>
          ))}
        </select>
      </div>

      <div className="limits-grid" style={{ margin: "10px 0" }}>
        <label>最大深度（外包深度 0）
          <input type="number" min={0} value={quota.max_depth}
                 onChange={(e) => setQuota({ ...quota, max_depth: Number(e.target.value) })} />
        </label>
        <label>单成员展开限额（字节）
          <input type="number" value={quota.max_item_bytes}
                 onChange={(e) => setQuota({ ...quota, max_item_bytes: Number(e.target.value) })} />
        </label>
        <label>范围展开总量（字节，缓存副本同样占用）
          <input type="number" value={quota.max_total_bytes}
                 onChange={(e) => setQuota({ ...quota, max_total_bytes: Number(e.target.value) })} />
        </label>
      </div>

      <div className="row">
        <button className="primary small" disabled={!archiveId || preparing} onClick={createSession}>
          {preparing ? "准备中…" : "创建查找会话并准备"}
        </button>
        <button className="danger small" disabled={!preparing} onClick={cancelPrep}>
          登记取消
        </button>
        {canQuery && (
          <button className="small" onClick={exportManifest}>导出清单（含源链与配额口径）</button>
        )}
        {sessions.length > 0 && (
          <select value={sessionId} onChange={(e) => { setSessionId(e.target.value); setWindowData(null); }}>
            {sessions.map((s) => (
              <option key={s.id} value={s.id}>
                {s.id} · {s.status} · {s.archive_id.slice(0, 8)}
              </option>
            ))}
          </select>
        )}
      </div>

      {session && (
        <>
          <dl className="kv" style={{ marginTop: 12 }}>
            <dt>会话 / 状态</dt>
            <dd className="mono">{session.id} · {session.status}
              {session.cancel_requested && <span className="badge amber" style={{ marginLeft: 8 }}>取消已登记</span>}
            </dd>
            <dt>源指纹</dt>
            <dd className="mono small-text">{session.source_sha256.slice(0, 20)}…
              {sourceInfo && (
                <span className={`badge ${sourceInfo.source_matches ? "green" : "red"}`} style={{ marginLeft: 8 }}>
                  {sourceInfo.source_matches ? "源包一致" : "源包已更换，旧结果不可跳入"}
                </span>
              )}
            </dd>
          </dl>

          {preparing && (
            <p className="muted small-text">
              准备进度：已纳入 {session.progress_json?.admitted_members ?? 0} 成员 ·
              原文字节 {session.progress_json?.range_bytes_used ?? 0} ·
              文本 {session.progress_json?.prepared_texts ?? 0} ·
              问题 {session.progress_json?.problems ?? 0}
            </p>
          )}

          {prep.status && (
            <div>
              <h3 className="small-text" style={{ margin: "12px 0 6px" }}>
                首次准备量（预建成本，不隐去）
              </h3>
              <table>
                <tbody>
                  <tr><td>准备状态</td><td>{prep.status}（最深第 {prep.max_depth_reached} 层）</td></tr>
                  <tr><td>纳入成员数</td><td className="mono">{prep.admitted_members}</td></tr>
                  <tr><td>本次范围原文字节（含缓存副本）</td><td className="mono">{prep.range_bytes_used?.toLocaleString()}</td></tr>
                  <tr><td>副本占用字节</td><td className="mono">{prep.copy_bytes_total?.toLocaleString()}</td></tr>
                  <tr><td>三元组索引字节</td><td className="mono">{prep.index_bytes_total?.toLocaleString()}</td></tr>
                </tbody>
              </table>
              <p className="muted small-text" style={{ marginTop: 6 }}>{prep.coverage_boundary}</p>

              <h3 className="small-text" style={{ margin: "12px 0 6px" }}>
                已准备文本（身份 = 外包 + 中央目录序号链）
              </h3>
              <div className="scroll-box" style={{ maxHeight: 180 }}>
                <table>
                  <thead><tr><th>序号链</th><th>显示路径（仅供阅读）</th><th>层</th><th className="right">展开字节</th><th className="right">索引字节</th></tr></thead>
                  <tbody>
                    {(prep.prepared_texts || []).map((t) => (
                      <tr key={t.node_id}>
                        <td className="tag-seq mono">{chainText(t.chain)}</td>
                        <td className="mono small-text">{t.display_path}</td>
                        <td>{t.depth}</td>
                        <td className="right mono small-text">{t.expanded_bytes.toLocaleString()}</td>
                        <td className="right mono small-text">{t.index_bytes.toLocaleString()}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>

              <h3 className="small-text" style={{ margin: "12px 0 6px" }}>
                未纳入/故障清单（这些不能算成“没有关键词”）
              </h3>
              <div className="scroll-box" style={{ maxHeight: 200 }}>
                <table>
                  <thead><tr><th>分类</th><th>序号链</th><th>成员</th><th>原因</th></tr></thead>
                  <tbody>
                    {(prep.problems || []).map((p, i) => (
                      <tr key={i}>
                        <td><span className="badge red">{PROBLEM_LABELS[p.category] || p.category}</span></td>
                        <td className="tag-seq mono small-text">{chainText(p.chain)}</td>
                        <td className="mono small-text">{p.name}</td>
                        <td className="small-text">{p.reason}</td>
                      </tr>
                    ))}
                    {(!prep.problems || prep.problems.length === 0) && (
                      <tr><td colSpan={4} className="muted">无</td></tr>
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {canQuery && (
            <div style={{ marginTop: 14 }}>
              <h3 className="small-text" style={{ margin: "0 0 6px" }}>连续查询（区分大小写的字面子串，不用正则）</h3>
              <div className="row">
                <input style={{ flex: 1 }} placeholder="输入查找词，少于三个码点也可正确回扫"
                       value={term} onChange={(e) => setTerm(e.target.value)}
                       onKeyDown={(e) => { if (e.key === "Enter") runQuery(); }} />
                <button className="primary small" onClick={runQuery}>查找</button>
              </div>

              {queries.map((q) => {
                const r = q.report_json || {};
                const noHit = (r.nodes_candidate ?? 0) - (r.nodes_with_hits ?? 0);
                return (
                  <div key={q.id} className="query-block">
                    <div className="row">
                      <strong className="mono">“{q.term}”</strong>
                      <span className="badge blue">{q.status}</span>
                      <span className="muted small-text">
                        实际解码/扫描 {r.decoded_bytes?.toLocaleString()} 字节 ·
                        索引读取 {r.index_bytes_read?.toLocaleString()} 字节 ·
                        索引筛除 {r.nodes_filtered_by_index} 个
                      </span>
                    </div>

                    <div className="three-col">
                      <div className="result-col">
                        <h4>① 已查无命中（{noHit} 个候选成员）</h4>
                        <p className="muted small-text">
                          这些成员通过索引候选并完成连续正文核验但无命中；覆盖口径：{r.coverage_boundary}
                        </p>
                      </div>
                      <div className="result-col">
                        <h4>② 实际命中（{r.hits?.length || 0} 处 / {r.nodes_with_hits || 0} 个成员）</h4>
                        {(r.hits || []).map((h, i) => (
                          <div key={i} className="hit-item">
                            <button className="small primary" onClick={() => openWindow(h)}>打开原文窗口</button>
                            <span className="tag-seq mono">{chainText(h.chain)}</span>
                            <span className="mono small-text">{h.display_path}</span>
                            <span className="muted small-text">
                              码点[{h.cp_start},{h.cp_end}) · 字节[{h.byte_start},{h.byte_end})
                            </span>
                            <div className="snippet mono">…{h.snippet}…</div>
                          </div>
                        ))}
                      </div>
                      <div className="result-col">
                        <h4>③ 未查原因（{r.not_searched?.length || 0} 个成员）</h4>
                        {(r.not_searched || []).map((n, i) => (
                          <div key={i} className="small-text">
                            <span className="tag-seq mono">{chainText(n.chain)}</span>
                            <span className="mono">{n.name}</span>：{n.reason}
                          </div>
                        ))}
                        {(!r.not_searched || r.not_searched.length === 0) && (
                          <p className="muted small-text">无（含准备阶段故障见上表，不计入查无命中）</p>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </>
      )}

      {windowData && (
        <div className="modal-mask" onClick={() => setWindowData(null)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <h3>真实原文窗口（按成员链从当前源包重开）</h3>
            <p className="mono small-text">
              成员链 {chainText(windowData.member.chain)} · {windowData.member.name} ·
              CRC {windowData.member.crc32}
            </p>
            <p className="muted small-text">
              命中码点[{windowData.hit.cp_start},{windowData.hit.cp_end}) ·
              源字节[{windowData.hit.byte_start},{windowData.hit.byte_end}) ·
              窗口码点[{windowData.window.cp_start},{windowData.window.cp_end}) ·
              窗口字节[{windowData.window.byte_start},{windowData.window.byte_end})
            </p>
            <pre className="origin-window">
              {windowData.window.text.slice(0, windowData.hit.cp_start - windowData.window.cp_start)}
              <mark>{windowData.hit.matched}</mark>
              {windowData.window.text.slice(windowData.hit.cp_end - windowData.window.cp_start)}
            </pre>
            <div className="row"><button className="small" onClick={() => setWindowData(null)}>关闭</button></div>
          </div>
        </div>
      )}
    </section>
  );
}
