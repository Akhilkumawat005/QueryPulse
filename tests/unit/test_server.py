from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from querypulse.ingestion import analyze_sql
from querypulse.server import create_app
from querypulse.storage import MetadataStore


async def _asgi_request(
    app: Any,
    method: str,
    path: str,
    *,
    body: bytes = b"",
) -> tuple[int, bytes]:
    """Minimal zero-dependency ASGI HTTP helper (no httpx required)."""
    status_code = 500
    body_chunks: list[bytes] = []
    sent = False

    headers = [(b"host", b"testserver")]
    if body:
        headers.append((b"content-type", b"application/json"))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers,
    }

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
        elif message["type"] == "http.response.body":
            body_chunks.append(bytes(message.get("body", b"")))

    await app(scope, receive, send)
    return status_code, b"".join(body_chunks)


def test_fastapi_explorer_and_live_playground_endpoints(tmp_path: Path) -> None:
    db_path = tmp_path / "ui_test.db"
    store = MetadataStore(db_path)
    q = analyze_sql("SELECT id FROM orders WHERE customer_id = 42", exec_count=100)
    store.save_workload("ui_demo", "sql_file", [q])

    app = create_app(db_path)

    # 1. HTML Explorer & Live Playground load cleanly
    status, html_bytes = asyncio.run(_asgi_request(app, "GET", "/"))
    assert status == 200
    assert b"QueryPulse Explorer" in html_bytes
    assert b"Live Playground" in html_bytes

    # 2. Health & Workloads
    status, health_bytes = asyncio.run(_asgi_request(app, "GET", "/api/health"))
    assert status == 200
    health = json.loads(health_bytes.decode("utf-8"))
    assert health["status"] == "ok"
    assert health["tables"] == 9

    status, wl_bytes = asyncio.run(_asgi_request(app, "GET", "/api/workloads"))
    assert status == 200
    assert json.loads(wl_bytes.decode("utf-8"))[0]["name"] == "ui_demo"

    status_404, _ = asyncio.run(_asgi_request(app, "GET", "/api/diffs/does-not-exist"))
    assert status_404 == 404

    # 3. Live Playground: SQL AST analyzer + PII scrubber
    sql_body = json.dumps(
        {
            "sql": (
                "-- freq: 200\n"
                "SELECT id FROM orders WHERE email = 'secret@example.com';\n"
                "UPDATE orders SET status = 'paid' WHERE id = 7;"
            )
        }
    ).encode("utf-8")
    status, res_bytes = asyncio.run(
        _asgi_request(app, "POST", "/api/playground/analyze-sql", body=sql_body)
    )
    assert status == 200
    parsed = json.loads(res_bytes.decode("utf-8"))
    assert len(parsed["queries"]) == 2
    assert "secret@example.com" not in parsed["queries"][0]["normalized_sql"]
    assert "orders" in parsed["write_profiles"]

    # 4. Live Playground: EXPLAIN JSON Plan-Tree Differ
    base_plan = json.dumps(
        [
            {
                "Plan": {
                    "Node Type": "Index Scan",
                    "Relation Name": "orders",
                    "Plan Rows": 10,
                    "Actual Rows": 10,
                    "Actual Loops": 1,
                    "Shared Hit Blocks": 12,
                }
            }
        ]
    )
    cand_plan = json.dumps(
        [
            {
                "Plan": {
                    "Node Type": "Seq Scan",
                    "Relation Name": "orders",
                    "Plan Rows": 10,
                    "Actual Rows": 10,
                    "Actual Loops": 1,
                    "Shared Hit Blocks": 800,
                }
            }
        ]
    )
    diff_body = json.dumps(
        {
            "baseline_json": base_plan,
            "candidate_json": cand_plan,
            "relation_pages": {"orders": 500},
        }
    ).encode("utf-8")
    status, diff_bytes = asyncio.run(
        _asgi_request(app, "POST", "/api/playground/diff-explain", body=diff_body)
    )
    assert status == 200
    diff_res = json.loads(diff_bytes.decode("utf-8"))
    assert diff_res["report"]["verdict"] == "FAIL"
    assert "SEQ_SCAN_FLIP" in diff_res["markdown"]
    assert json.loads(diff_res["sarif"])["version"] == "2.1.0"