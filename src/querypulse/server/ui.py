# ruff: noqa: E501
from __future__ import annotations

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>QueryPulse Explorer &amp; Live Playground</title>
  <style>
    :root {
      --bg: #0b1020;
      --panel: #131a2e;
      --panel-alt: #1a233d;
      --border: #273357;
      --text: #e6ecff;
      --muted: #93a4cc;
      --accent: #38bdf8;
      --pass: #22c55e;
      --warn: #f59e0b;
      --fail: #ef4444;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }
    header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 10px;
      padding: 16px 24px;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
    }
    header h1 { margin: 0; font-size: 1.25rem; letter-spacing: 0.02em; }
    header span { color: var(--accent); font-size: 0.85rem; }
    main { max-width: 1280px; margin: 0 auto; padding: 24px; }
    .stats {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
      gap: 14px;
      margin-bottom: 20px;
    }
    .card {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
      margin-bottom: 16px;
    }
    .card .label { color: var(--muted); font-size: 0.8rem; text-transform: uppercase; }
    .card .value { font-size: 1.6rem; font-weight: 700; margin-top: 4px; }
    .tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 18px; }
    .tab {
      background: var(--panel);
      color: var(--muted);
      border: 1px solid var(--border);
      padding: 9px 16px;
      border-radius: 8px;
      cursor: pointer;
      font-weight: 600;
    }
    .tab.active { background: var(--accent); color: #061224; border-color: var(--accent); }
    .section { display: none; }
    .section.active { display: block; }
    .controls { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin-bottom: 16px; }
    select, textarea, input[type="text"] {
      background: var(--panel-alt);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 8px 12px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.84rem;
    }
    select { min-width: 280px; font-family: inherit; }
    textarea { width: 100%; min-height: 150px; resize: vertical; }
    .btn {
      background: var(--accent);
      color: #061224;
      border: none;
      border-radius: 6px;
      padding: 8px 16px;
      font-weight: 700;
      cursor: pointer;
    }
    .btn.secondary {
      background: var(--panel-alt);
      color: var(--text);
      border: 1px solid var(--border);
    }
    .grid-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; }
    @media (max-width: 820px) { .grid-2 { grid-template-columns: 1fr; } }
    table {
      width: 100%;
      border-collapse: collapse;
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
      margin-bottom: 16px;
    }
    th, td {
      text-align: left;
      padding: 10px 12px;
      border-bottom: 1px solid var(--border);
      font-size: 0.88rem;
      vertical-align: top;
    }
    th { background: var(--panel-alt); color: var(--muted); font-weight: 600; }
    tr.clickable:hover { background: rgba(56, 189, 248, 0.08); cursor: pointer; }
    .badge {
      display: inline-block;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 0.75rem;
      font-weight: 700;
    }
    .PASS { background: rgba(34, 197, 94, 0.18); color: var(--pass); }
    .WARN { background: rgba(245, 158, 11, 0.18); color: var(--warn); }
    .FAIL { background: rgba(239, 68, 68, 0.18); color: var(--fail); }
    code, pre {
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 0.82rem;
      color: #bae6fd;
    }
    pre {
      background: var(--panel-alt);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      overflow-x: auto;
      white-space: pre-wrap;
    }
    .copy-btn {
      background: var(--panel-alt);
      color: var(--accent);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 4px 10px;
      cursor: pointer;
      font-size: 0.78rem;
    }
    .copy-btn:hover { border-color: var(--accent); }
    .chart-box {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px;
      margin-bottom: 16px;
    }
    .empty { color: var(--muted); padding: 18px; text-align: center; }
    .err { color: var(--fail); font-weight: 600; }
      .brand { display: flex; align-items: center; gap: 10px; }
    .brand svg { flex-shrink: 0; }
  </style>
  <link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 36 36'%3E%3Crect width='36' height='36' rx='9' fill='%230f172a' stroke='%2338bdf8' stroke-width='2.5'/%3E%3Cpolyline points='6,19 12,19 15,12 19,25 22,17 25,19 30,19' fill='none' stroke='%2338bdf8' stroke-width='3' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E" />
</head>
<body>
  <header>
    <div class="brand">
      <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 36 36" width="32" height="32" aria-hidden="true">
        <rect width="36" height="36" rx="9" fill="#0f172a" stroke="#38bdf8" stroke-width="2" />
        <ellipse cx="18" cy="11" rx="8.5" ry="3" fill="none" stroke="#93a4cc" stroke-width="1.5" />
        <path d="M9.5 11v13c0 1.7 3.8 3 8.5 3s8.5-1.3 8.5-3V11" fill="none" stroke="#93a4cc" stroke-width="1.5" />
        <polyline points="6,19 12,19 15,13 19,24 22,17 25,19 30,19" fill="none" stroke="#38bdf8" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" />
      </svg>
      <h1>QueryPulse Explorer</h1>
    </div>
    <span id="health-status">Loading store...</span>
  </header>
  <main>
    <div class="stats">
      <div class="card"><div class="label">Workloads</div><div id="st-w" class="value">-</div></div>
      <div class="card"><div class="label">Snapshots</div><div id="st-s" class="value">-</div></div>
      <div class="card"><div class="label">Diff Runs</div><div id="st-d" class="value">-</div></div>
      <div class="card"><div class="label">Advice Runs</div><div id="st-a" class="value">-</div></div>
    </div>

    <div class="tabs">
      <button class="tab active" data-tab="diffs">Plan-Diff Explorer</button>
      <button class="tab" data-tab="advices">Index Advisor &amp; Pareto Frontier</button>
      <button class="tab" data-tab="verifications">Shadow Verifications</button>
      <button class="tab" data-tab="playground">Live Playground</button>
    </div>

    <section id="tab-diffs" class="section active">
      <div class="controls">
        <label for="diff-select">Diff Run:</label>
        <select id="diff-select"></select>
      </div>
      <div id="diff-table-wrap"></div>
      <div id="diff-detail-wrap"></div>
    </section>

    <section id="tab-advices" class="section">
      <div class="controls">
        <label for="advice-select">Advice Run:</label>
        <select id="advice-select"></select>
      </div>
      <div class="chart-box">
        <div class="label" style="margin-bottom:8px;">
          Storage Budget (KiB) vs. Workload Cost Pareto Frontier
        </div>
        <svg id="pareto-svg" viewBox="0 0 760 220" width="100%" height="220"></svg>
      </div>
      <div id="advice-table-wrap"></div>
    </section>

    <section id="tab-verifications" class="section">
      <div id="ver-table-wrap"></div>
    </section>

    <section id="tab-playground" class="section">
      <div class="card">
        <div class="label" style="margin-bottom:8px;">
          1. Live SQL AST Fingerprinter, PII Scrubber &amp; HOT Write Profiler (pglast)
        </div>
        <textarea id="pg-sql-input">-- freq: 450
SELECT o.id, o.total
FROM orders o
WHERE o.customer_email = 'alice@example.com' AND o.status = 'pending'
ORDER BY o.created_at DESC LIMIT 20;

-- freq: 120
UPDATE orders SET status = 'shipped' WHERE id = 99182;</textarea>
        <div class="controls" style="margin-top:10px; margin-bottom:0;">
          <button id="btn-run-sql" class="btn">Analyze SQL Workload</button>
        </div>
        <div id="pg-sql-out" style="margin-top:14px;"></div>
      </div>

      <div class="card">
        <div class="label" style="margin-bottom:8px;">
          2. Live EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) Plan-Tree Differ
        </div>
        <div class="grid-2">
          <div>
            <div class="label" style="margin-bottom:4px;">Baseline EXPLAIN JSON</div>
            <textarea id="pg-base-json"></textarea>
          </div>
          <div>
            <div class="label" style="margin-bottom:4px;">Candidate EXPLAIN JSON</div>
            <textarea id="pg-cand-json"></textarea>
          </div>
        </div>
        <div class="controls" style="margin-top:10px; margin-bottom:0;">
          <button id="btn-run-diff" class="btn">Run Plan Regression Gate</button>
          <button id="btn-load-sample" class="btn secondary">Load Seq Scan Regression Sample</button>
        </div>
        <div id="pg-diff-out" style="margin-top:14px;"></div>
      </div>
    </section>
  </main>

  <script>
    const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));

    document.querySelectorAll(".tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
        document.querySelectorAll(".section").forEach((s) => s.classList.remove("active"));
        btn.classList.add("active");
        document.getElementById("tab-" + btn.dataset.tab).classList.add("active");
      });
    });

    async function fetchJSON(url, opts) {
      const res = await fetch(url, opts);
      if (!res.ok) {
        let msg = await res.text();
        try { msg = JSON.parse(msg).detail || msg; } catch (_) {}
        throw new Error(msg);
      }
      return res.json();
    }

    function renderPareto(frontier) {
      const svg = document.getElementById("pareto-svg");
      if (!frontier || frontier.length === 0) {
        svg.innerHTML = '<text x="380" y="110" fill="#93a4cc" text-anchor="middle">'
          + 'No frontier points recorded</text>';
        return;
      }
      const padL = 70, padR = 25, padT = 20, padB = 36, W = 760, H = 220;
      const maxX = Math.max(...frontier.map((p) => p.used_bytes / 1024), 1);
      const maxY = Math.max(...frontier.map((p) => p.workload_cost), 1);
      const sx = (kb) => padL + (kb / maxX) * (W - padL - padR);
      const sy = (cost) => H - padB - (cost / maxY) * (H - padT - padB);

      const pts = frontier.map((p) => `${sx(p.used_bytes / 1024).toFixed(1)},`
        + `${sy(p.workload_cost).toFixed(1)}`).join(" ");
      let html = `
        <line x1="${padL}" y1="${H - padB}" x2="${W - padR}" y2="${H - padB}" stroke="#273357"/>
        <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${H - padB}" stroke="#273357"/>
        <polyline fill="none" stroke="#38bdf8" stroke-width="2.5" points="${pts}" />
        <text x="${W / 2}" y="${H - 8}" fill="#93a4cc" font-size="11" text-anchor="middle">
          Index Storage Used (KiB)
        </text>
        <text x="14" y="${H / 2}" fill="#93a4cc" font-size="11"
              transform="rotate(-90 14 ${H / 2})" text-anchor="middle">Planner Cost</text>
      `;
      frontier.forEach((p) => {
        const cx = sx(p.used_bytes / 1024).toFixed(1);
        const cy = sy(p.workload_cost).toFixed(1);
        html += `<circle cx="${cx}" cy="${cy}" r="5" fill="#22c55e">`
          + `<title>Step ${p.step}: ${(p.used_bytes / 1024).toFixed(1)} KiB | `
          + `Cost ${p.workload_cost.toFixed(1)}</title></circle>`;
      });
      svg.innerHTML = html;
    }

    function renderAlignmentCard(qd) {
      const rows = (qd.alignments || []).map((a) => `
        <tr>
          <td><span class="badge ${a.status === 'CHANGED' ? 'WARN' : 'PASS'}">${esc(a.status)}</span></td>
          <td>${esc(a.baseline_node_type || '-')} &rarr; ${esc(a.candidate_node_type || '-')}</td>
          <td>${esc(a.relation_name || (a.target_relations || []).join(', ') || '-')}</td>
          <td>${a.baseline_exclusive_buffers} &rarr; ${a.candidate_exclusive_buffers}</td>
          <td>${a.baseline_q_error ?? '-'} &rarr; ${a.candidate_q_error ?? '-'}</td>
        </tr>
      `).join("");
      return `
        <div class="card">
          <div class="label">Aligned Operator Tree — ${esc(qd.fingerprint.slice(0, 12))}</div>
          <p><code>${esc(qd.normalized_sql)}</code></p>
          <table>
            <thead><tr><th>Status</th><th>Operator</th><th>Relation</th>
              <th>Excl. Buffers</th><th>q-error</th></tr></thead>
            <tbody>${rows || '<tr><td colspan="5" class="empty">No alignments</td></tr>'}</tbody>
          </table>
        </div>`;
    }

    async function loadDiff(diffId) {
      const report = await fetchJSON("/api/diffs/" + encodeURIComponent(diffId));
      const wrap = document.getElementById("diff-table-wrap");
      const detail = document.getElementById("diff-detail-wrap");
      detail.innerHTML = "";
      const rows = report.query_diffs.map((qd, idx) => `
        <tr class="clickable" data-idx="${idx}">
          <td><span class="badge ${esc(qd.verdict)}">${esc(qd.verdict)}</span></td>
          <td><code>${esc(qd.fingerprint.slice(0, 12))}</code></td>
          <td><code>${esc(qd.primary_rule)}</code></td>
          <td>${qd.baseline_buffers} &rarr; ${qd.candidate_buffers} (${qd.buffer_ratio.toFixed(2)}x)</td>
          <td>${esc(qd.summary)}</td>
        </tr>
      `).join("");
      wrap.innerHTML = `
        <table>
          <thead><tr><th>Verdict</th><th>Fingerprint</th><th>Rule</th>
            <th>Buffers</th><th>Summary (Click row to inspect nodes)</th></tr></thead>
          <tbody>${rows || '<tr><td colspan="5" class="empty">No compared queries</td></tr>'}</tbody>
        </table>`;
      wrap.querySelectorAll("tr.clickable").forEach((tr) => {
        tr.addEventListener("click", () => {
          detail.innerHTML = renderAlignmentCard(report.query_diffs[Number(tr.dataset.idx)]);
        });
      });
      if (report.query_diffs.length > 0) detail.innerHTML = renderAlignmentCard(report.query_diffs[0]);
    }

    async function loadAdvice(adviceId) {
      const report = await fetchJSON("/api/advices/" + encodeURIComponent(adviceId));
      renderPareto(report.frontier);
      const wrap = document.getElementById("advice-table-wrap");
      const allRecs = [...(report.recommendations || []), ...(report.shadow_candidates || [])];
      const rows = allRecs.map((r) => `
        <tr>
          <td>${esc(r.table_name)}</td>
          <td>${esc(r.access_method)} (${esc(r.eval_track)})</td>
          <td>${r.est_bytes > 0 ? (r.est_bytes / 1024).toFixed(1) + " KiB" : "Shadow"}</td>
          <td>${r.breaks_hot_cols.length ? '<span class="badge WARN">breaks: '
            + esc(r.breaks_hot_cols.join(', ')) + '</span>'
            : '<span class="badge PASS">HOT-safe</span>'}</td>
          <td><code>${esc(r.ddl_sql)}</code></td>
          <td><button class="copy-btn" data-ddl="${esc(r.ddl_sql)}">Copy DDL</button></td>
        </tr>
      `).join("");
      wrap.innerHTML = `
        <table>
          <thead><tr><th>Table</th><th>Method</th><th>Est. Size</th>
            <th>HOT Impact</th><th>Recommended DDL</th><th></th></tr></thead>
          <tbody>${rows || '<tr><td colspan="6" class="empty">No recommendations</td></tr>'}</tbody>
        </table>`;
      wrap.querySelectorAll(".copy-btn").forEach((btn) => {
        btn.addEventListener("click", async () => {
          await navigator.clipboard.writeText(btn.dataset.ddl);
          btn.textContent = "Copied!";
          setTimeout(() => { btn.textContent = "Copy DDL"; }, 1200);
        });
      });
    }

    function loadSampleExplain() {
      const baseSample = [{
        "Plan": {
          "Node Type": "Index Scan",
          "Relation Name": "orders",
          "Index Name": "idx_orders_customer",
          "Index Cond": "(customer_id = 42)",
          "Total Cost": 24.5,
          "Plan Rows": 12,
          "Actual Rows": 12,
          "Actual Loops": 1,
          "Actual Total Time": 0.42,
          "Shared Hit Blocks": 18,
          "Index Searches": 1
        },
        "Execution Time": 0.48
      }];
      const candSample = [{
        "Plan": {
          "Node Type": "Seq Scan",
          "Relation Name": "orders",
          "Filter": "(customer_id = 42)",
          "Total Cost": 1840.0,
          "Plan Rows": 12,
          "Actual Rows": 12,
          "Actual Loops": 1,
          "Actual Total Time": 19.6,
          "Shared Hit Blocks": 940
        },
        "Execution Time": 19.8
      }];
      document.getElementById("pg-base-json").value = JSON.stringify(baseSample, null, 2);
      document.getElementById("pg-cand-json").value = JSON.stringify(candSample, null, 2);
    }

    document.getElementById("btn-load-sample").addEventListener("click", () => {
      loadSampleExplain();
      document.getElementById("btn-run-diff").click();
    });

    document.getElementById("btn-run-sql").addEventListener("click", async () => {
      const out = document.getElementById("pg-sql-out");
      out.innerHTML = "Analyzing...";
      try {
        const data = await fetchJSON("/api/playground/analyze-sql", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ sql: document.getElementById("pg-sql-input").value }),
        });
        const rows = data.queries.map((q) => `
          <tr>
            <td><code>${esc(q.fingerprint.slice(0, 12))}</code></td>
            <td>${esc(q.stmt_type)}</td>
            <td>${q.exec_count}</td>
            <td>${esc(q.tables.join(", "))}</td>
            <td>${q.predicates.map((p) => `${esc(p.column)} (${esc(p.kind)})`).join(", ") || "-"}</td>
            <td><code>${esc(q.normalized_sql)}</code></td>
          </tr>
        `).join("");
        const hotRows = Object.values(data.write_profiles || {}).map((wp) =>
          `Table <b>${esc(wp.table)}</b>: updates=${wp.update_count}, `
          + `mutated cols=${esc(Object.keys(wp.updated_columns).join(", ") || "none")}`
        ).join(" | ");
        out.innerHTML = `
          <table>
            <thead><tr><th>Fingerprint</th><th>Type</th><th>Freq</th>
              <th>Tables</th><th>Extracted Predicates</th><th>PII-Scrubbed SQL</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
          <div style="font-size:0.86rem;color:#93a4cc;">HOT Write Profile: ${hotRows || "None"}</div>`;
      } catch (err) {
        out.innerHTML = `<div class="err">${esc(err.message)}</div>`;
      }
    });

    document.getElementById("btn-run-diff").addEventListener("click", async () => {
      const out = document.getElementById("pg-diff-out");
      out.innerHTML = "Diffing plans...";
      try {
        const data = await fetchJSON("/api/playground/diff-explain", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            baseline_json: document.getElementById("pg-base-json").value,
            candidate_json: document.getElementById("pg-cand-json").value,
            relation_pages: { orders: 500 },
          }),
        });
        const rep = data.report;
        const qd = rep.query_diffs[0];
        out.innerHTML = `
          <div style="margin-bottom:10px;">
            Verdict: <span class="badge ${esc(rep.verdict)}">${esc(rep.verdict)}</span>
            &nbsp; Rule: <code>${esc(qd.primary_rule)}</code>
            &nbsp; Buffers: <b>${qd.baseline_buffers} &rarr; ${qd.candidate_buffers} (${qd.buffer_ratio.toFixed(2)}x)</b>
          </div>
          ${renderAlignmentCard(qd)}
          <div class="label" style="margin-bottom:6px;">GitHub PR Markdown Report</div>
          <pre>${esc(data.markdown)}</pre>`;
      } catch (err) {
        out.innerHTML = `<div class="err">${esc(err.message)}</div>`;
      }
    });

    async function bootstrap() {
      loadSampleExplain();
      const [health, workloads, snapshots, diffs, advices, verifications] = await Promise.all([
        fetchJSON("/api/health"),
        fetchJSON("/api/workloads"),
        fetchJSON("/api/snapshots"),
        fetchJSON("/api/diffs"),
        fetchJSON("/api/advices"),
        fetchJSON("/api/verifications"),
      ]);
      document.getElementById("health-status").textContent =
        `v${health.version} | SQLite (${health.tables} tables)`;
      document.getElementById("st-w").textContent = workloads.length;
      document.getElementById("st-s").textContent = snapshots.length;
      document.getElementById("st-d").textContent = diffs.length;
      document.getElementById("st-a").textContent = advices.length;

      const diffSel = document.getElementById("diff-select");
      if (diffs.length) {
        diffSel.innerHTML = diffs.map((d) =>
          `<option value="${esc(d.id)}">[${esc(d.verdict)}] ${esc(d.baseline_label)} -> `
          + `${esc(d.candidate_label)} (${esc(d.id.slice(0, 8))})</option>`
        ).join("");
        diffSel.addEventListener("change", () => loadDiff(diffSel.value));
        await loadDiff(diffs[0].id);
      } else {
        document.getElementById("diff-table-wrap").innerHTML =
          '<div class="card empty">No diff runs yet. Try the Live Playground tab!</div>';
      }

      const advSel = document.getElementById("advice-select");
      if (advices.length) {
        advSel.innerHTML = advices.map((a) =>
          `<option value="${esc(a.id)}">[${esc(a.solver)}] ${esc(a.workload_name)} `
          + `(${a.index_count} indexes, ${esc(a.id.slice(0, 8))})</option>`
        ).join("");
        advSel.addEventListener("change", () => loadAdvice(advSel.value));
        await loadAdvice(advices[0].id);
      } else {
        renderPareto([]);
        document.getElementById("advice-table-wrap").innerHTML =
          '<div class="card empty">No advice runs yet.</div>';
      }

      const verWrap = document.getElementById("ver-table-wrap");
      const vRows = verifications.map((v) => `
        <tr>
          <td><code>${esc((v.verification_id || "").slice(0, 12))}</code></td>
          <td><code>${esc(v.advice_run_id.slice(0, 12))}</code></td>
          <td>${v.baseline_p95_ms.toFixed(2)} &rarr; ${v.verified_p95_ms.toFixed(2)} ms
              (${v.p95_drop_pct >= 0 ? "-" : "+"}${Math.abs(v.p95_drop_pct).toFixed(1)}%)</td>
          <td>${v.baseline_total_buffers} &rarr; ${v.verified_total_buffers}
              (-${v.buffer_drop_pct.toFixed(1)}%)</td>
          <td>${(v.physical_index_bytes / 1024).toFixed(1)} KiB</td>
        </tr>
      `).join("");
      verWrap.innerHTML = `
        <table>
          <thead><tr><th>Verification ID</th><th>Advice ID</th><th>p95 Latency</th>
            <th>Total Buffers</th><th>Physical Index Size</th></tr></thead>
          <tbody>${vRows || '<tr><td colspan="5" class="empty">No verifications yet.</td></tr>'}</tbody>
        </table>`;
    }
    bootstrap().catch((err) => {
      document.getElementById("health-status").textContent = "Error: " + err.message;
    });
  </script>
</body>
</html>
"""