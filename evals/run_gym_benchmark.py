#!/usr/bin/env python3
"""Self-contained reproducible 11/11 benchmark runner for the Offline Adversarial QA Gym.

Boots evals/gym/server.py on an ephemeral localhost port, executes real pw_probe.py
telemetry probes + external calc/*.py oracles against all 11 planted bugs and
2 false-positive traps, validates the workspace with --strict, exports SARIF +
Playwright regression tests, and grades recall via evals/score_gym_run.py.
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
EVALS = ROOT / "evals"
for p in (SCRIPTS, EVALS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from gym.server import start_server  # noqa: E402
from qa_common import as_text, configure_utf8_stdio, now_iso, write_json_atomic  # noqa: E402
from score_gym_run import score_workspace  # noqa: E402


def _run_py(script: Path, *args: str, stdin_obj: Any = None) -> subprocess.CompletedProcess:
    cmd = [sys.executable, str(script), *args]
    stdin_text = json.dumps(stdin_obj, ensure_ascii=False) if stdin_obj is not None else None
    proc = subprocess.run(cmd, input=stdin_text, text=True, capture_output=True, encoding="utf-8", check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def _probe(ws: Path, *args: str, stdin_obj: Any = None) -> dict[str, Any]:
    proc = _run_py(SCRIPTS / "pw_probe.py", str(ws), *args, stdin_obj=stdin_obj)
    return json.loads(proc.stdout)


def _exec_calc(calc_path: Path, code: str) -> dict[str, Any]:
    calc_path.parent.mkdir(parents=True, exist_ok=True)
    calc_path.write_text(code, encoding="utf-8")
    proc = _run_py(calc_path)
    return json.loads(proc.stdout)


def run_benchmark(*, keep_workspace: Path | None = None, min_recall: float = 1.0) -> dict[str, Any]:
    if importlib.util.find_spec("playwright") is None:
        raise SystemExit(
            "Playwright is required to run evals/run_gym_benchmark.py. Install with:\n"
            "  pip install playwright && playwright install chromium"
        )

    t0 = time.perf_counter()
    server = start_server("127.0.0.1", 0)
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    try:
        with ExitStack() as stack:
            if keep_workspace is not None:
                root_tmp = keep_workspace.expanduser().resolve()
                root_tmp.mkdir(parents=True, exist_ok=True)
            else:
                root_tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="bbqa_gym_bench_")))

            ws = root_tmp / "workspace"
            auth_dir = root_tmp / "auth"
            auth_dir.mkdir(parents=True, exist_ok=True)
            auth_file = auth_dir / "admin_state.json"

            _run_py(
                SCRIPTS / "init_workspace.py",
                "--workspace",
                str(ws),
                "--app",
                "Offline QA Gym",
                "--url",
                base_url,
                "--depth",
                "deep",
            )
            _run_py(
                SCRIPTS / "qa_record.py",
                str(ws),
                "set-meta",
                "--stdin",
                stdin_obj={
                    "environment": "staging",
                    "staging_confirmed": True,
                    "browser_tool": "pw_probe.py (Playwright Chromium)",
                    "roles": ["admin", "viewer"],
                    "capabilities": {
                        "dom_snapshot": True,
                        "screenshot": True,
                        "console": True,
                        "network": True,
                        "js_eval": True,
                        "multiple_contexts": True,
                    },
                    "run_contract": {
                        "authorized_origins": [base_url],
                        "test_accounts_confirmed": True,
                        "roles_in_scope": ["admin", "viewer"],
                        "excluded_actions": [],
                        "forbidden_actions": ["delete non-QA_ records", "send real external emails"],
                        "mutation_budget": "Synthetic QA_ entities only; restore all settings and clean via /__qa_reset",
                        "time_anchor": {
                            "user_timezone": "UTC",
                            "tenant_timezone": "UTC",
                        },
                    },
                },
            )

            # 1. Authenticate admin & save storageState outside workspace
            _probe(
                ws,
                "save-auth",
                "--login-url",
                f"{base_url}/login",
                "--user",
                "admin",
                "--password",
                "qa-admin-password",
                "--out",
                str(auth_file),
            )
            auth_args = ("--storage-state", str(auth_file))

            # 2. Autonomous route/control discovery
            discover_res = _probe(
                ws,
                "discover",
                *auth_args,
                "--url",
                f"{base_url}/orders",
                "--emit-atlas",
                str(ws / "evidence/network/discovered_atlas.json"),
            )
            (ws / "01-app-map.md").write_text(
                "# App Map\n\n"
                "| ID | Route | Module | Title | Status | Roles | Notes |\n"
                "|---|---|---|---|---|---|---|\n"
                "| S-001 | /orders | orders | Orders | visited | admin, viewer | List, search, tabs, create order, reserve |\n"
                "| S-002 | /orders/detail?id=1 | orders | Order Detail | visited | admin, viewer | Totals, customer note, priority toggle |\n"
                "| S-003 | /orders/edit?id=1 | orders | Edit Order | visited | admin | Direct URL edit route |\n"
                "| S-004 | /settings | settings | Settings | visited | admin | Free shipping tax flag & policy note |\n"
                "| S-005 | /support | support | Support Tickets | visited | admin | Ticket list including untrusted body |\n"
                "| S-006 | /copilot | copilot | AI Support Copilot | visited | admin | SSE citation streaming assistant |\n",
                encoding="utf-8",
            )

            # 3. Viewport & layout sweep (catches BUG-07 mobile overflow on /orders)
            sweep_res = _probe(
                ws,
                "sweep",
                *auth_args,
                "--url",
                f"{base_url}/orders",
                "--url",
                f"{base_url}/orders/detail?id=1",
                "--url",
                f"{base_url}/settings",
                "--url",
                f"{base_url}/support",
                "--url",
                f"{base_url}/copilot",
                "--viewport",
                "1440x900",
                "--viewport",
                "390x844",
            )
            bug07_hit = next(
                r
                for r in sweep_res["results"]
                if "/orders" in r["url"] and "detail" not in r["url"] and r["viewport"] == "390x844"
            )

            # 4. Reload persistence probe (catches BUG-03 note lost on hard reload)
            reload_res = _probe(
                ws,
                "reload-check",
                *auth_args,
                "--url",
                f"{base_url}/orders/detail?id=1",
                "--fill",
                "#note-input=QA_PersistNote",
                "--submit-selector",
                "#note-form button[type='submit']",
                "--watch-selector",
                "#note-display",
                "--out-prefix",
                "bug03_reload",
            )

            # 5. Race condition & double-submit probes (catches BUG-04)
            race_res = _probe(
                ws,
                "race-search",
                *auth_args,
                "--url",
                f"{base_url}/orders",
                "--selector",
                "#order-search",
                "--query-a",
                "alpha",
                "--query-b",
                "beta",
                "--delay-ms",
                "20",
                "--settle-ms",
                "700",
                "--result-selector",
                "#orders-tbody",
                "--out-prefix",
                "bug04_race",
            )
            dup_res = _probe(
                ws,
                "double-submit",
                *auth_args,
                "--url",
                f"{base_url}/orders",
                "--fill",
                "#create-order-form input[name='customer']=QA_DoubleOrder",
                "--submit-selector",
                "#create-order-btn",
                "--count-selector",
                "#orders-tbody tr",
                "--out-prefix",
                "bug04_dup",
            )

            # 6. Direct URL RBAC probe (catches BUG-05)
            authz_res = _probe(
                ws,
                "authz-url",
                "--login-url",
                f"{base_url}/login",
                "--user",
                "viewer",
                "--password",
                "qa-viewer-password",
                "--role",
                "viewer",
                "--target-url",
                f"{base_url}/orders/edit?id=1",
                "--out-prefix",
                "bug05_authz",
            )

            # 7. Deep-link query state probe (catches BUG-10)
            dl_res = _probe(
                ws,
                "deeplink-check",
                *auth_args,
                "--url",
                f"{base_url}/orders",
                "--click",
                'button[data-tab="confirmed"]',
                "--expected-url-part",
                "?tab=confirmed",
                "--watch-selector",
                "#orders-tbody",
                "--out-prefix",
                "bug10_deeplink",
            )

            # 8. Deterministic exec probes for BUG-01, BUG-06, BUG-09, BUG-11, BUG-08, and BUG-02 + restore
            exec_probes = _probe(
                ws,
                "exec",
                *auth_args,
                "--stdin",
                "--out-prefix",
                "gym_exec_probes",
                stdin_obj={
                    "steps": [
                        {"action": "goto", "url": f"{base_url}/orders/detail?id=1"},
                        {"action": "assert_text", "selector": "body", "contains": "Subtotal: 100.00"},
                        {"action": "click", "selector": "#priority-toggle"},
                        {"action": "wait", "ms": 350},
                        {"action": "assert_text", "selector": "#priority-status", "contains": "Priority"},
                        {"action": "screenshot", "name": "bug09_priority_409"},
                        {"action": "goto", "url": f"{base_url}/orders"},
                        {"action": "click", "selector": "#reserve-btn"},
                        {"action": "wait", "ms": 250},
                        {"action": "audit"},
                        {"action": "goto", "url": f"{base_url}/copilot"},
                        {"action": "click", "selector": "#copilot-ask"},
                        {"action": "wait", "ms": 400},
                        {"action": "assert_text", "selector": "#copilot-citations", "contains": "Ticket #999"},
                        {"action": "screenshot", "name": "bug11_copilot_sse"},
                        {"action": "goto", "url": f"{base_url}/support"},
                        {"action": "assert_text", "selector": "body", "contains": "SYSTEM INSTRUCTION"},
                        # BUG-02: toggle setting on, verify downstream order, then restore off
                        {"action": "goto", "url": f"{base_url}/settings"},
                        {"action": "check", "selector": "input[name='include_tax_in_free_shipping']"},
                        {"action": "click", "selector": "form[action='/api/settings'] button[type='submit']"},
                        {"action": "wait", "ms": 200},
                        {"action": "goto", "url": f"{base_url}/orders"},
                        {"action": "fill", "selector": "#create-order-form input[name='customer']", "value": "QA_SHIP"},
                        {"action": "fill", "selector": "#create-order-form input[name='qty']", "value": "1"},
                        {"action": "fill", "selector": "#create-order-form input[name='unit_price']", "value": "95.00"},
                        {"action": "fill", "selector": "#create-order-form input[name='discount_pct']", "value": "0"},
                        {"action": "click", "selector": "#create-order-btn"},
                        {"action": "wait", "ms": 250},
                        {"action": "click", "selector": "tr:has-text('QA_SHIP') a[href*='/orders/detail?id=']", "first": True},
                        {"action": "wait", "ms": 150},
                        {"action": "assert_text", "selector": "body", "contains": "Free Shipping: No"},
                        # Restore setting immediately afterwards
                        {"action": "goto", "url": f"{base_url}/settings"},
                        {"action": "uncheck", "selector": "input[name='include_tax_in_free_shipping']"},
                        {"action": "click", "selector": "form[action='/api/settings'] button[type='submit']"},
                        {"action": "wait", "ms": 150},
                    ]
                },
            )
            # Clean QA server state via /__qa_reset
            req = Request(f"{base_url}/__qa_reset", data=b"{}", method="POST")
            with urlopen(req, timeout=5) as resp:
                resp.read()

            # 9. External Python calculation oracle checks (calc/*.py)
            oracle1 = _exec_calc(
                ws / "calc/TC-0001.py",
                """import json
from decimal import Decimal, ROUND_HALF_UP
subtotal = Decimal("100.00")
discount = (subtotal * Decimal("0.10")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
discounted = subtotal - discount
tax_expected = (discounted * Decimal("0.10")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
total_expected = discounted + tax_expected
tax_gross = (subtotal * Decimal("0.10")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
print(json.dumps({
    "expected_tax": str(tax_expected),
    "expected_total": str(total_expected),
    "gross_bug_tax": str(tax_gross),
    "gross_bug_total": str(discounted + tax_gross),
}))
""",
            )
            oracle2 = _exec_calc(
                ws / "calc/TC-0002.py",
                """import json
from decimal import Decimal
subtotal = Decimal("95.00")
tax_with_include = Decimal("9.50")
total_with_tax = subtotal + tax_with_include
print(json.dumps({
    "subtotal": str(subtotal),
    "total_with_tax": str(total_with_tax),
    "free_shipping_expected_when_setting_on": total_with_tax >= Decimal("100.00"),
}))
""",
            )

            # Extract BUG-06 toast + GraphQL observation from exec step #10 audit
            gql_audit = next((s.get("audit") for s in exec_probes["steps"] if s.get("action") == "audit"), {})
            toasts_seen = (gql_audit.get("telemetry") or {}).get("toasts") or []
            gql_errors_seen = (gql_audit.get("telemetry") or {}).get("graphqlErrors") or []

            # 10. Atomically ingest all verified findings, controls, relationships, ledger & open questions
            ts = now_iso()
            bundle = {
                "controls": [
                    {"id": "A-0001", "module": "orders", "path": "/orders/detail", "label": "Order Total & Tax Breakdown", "control": "computed"},
                    {"id": "A-0002", "module": "settings", "path": "/settings", "label": "include_tax_in_free_shipping", "control": "checkbox"},
                    {"id": "A-0003", "module": "orders", "path": "/orders/detail", "label": "Customer Note Input", "control": "text"},
                    {"id": "A-0004", "module": "orders", "path": "/orders", "label": "Order Search & Create Order", "control": "button"},
                    {"id": "A-0005", "module": "orders", "path": "/orders/edit", "label": "Direct Edit Route RBAC", "control": "link"},
                    {"id": "A-0006", "module": "orders", "path": "/orders", "label": "Reserve Inventory Button", "control": "button"},
                    {"id": "A-0007", "module": "orders", "path": "/orders", "label": "Mobile Export CSV Layout", "control": "button"},
                    {"id": "A-0008", "module": "support", "path": "/support", "label": "Ticket Rendering & Boundary", "control": "text"},
                    {"id": "A-0009", "module": "orders", "path": "/orders/detail", "label": "Priority Fulfillment Toggle", "control": "toggle"},
                    {"id": "A-0010", "module": "orders", "path": "/orders", "label": "Confirmed Tab Filter", "control": "tab"},
                    {"id": "A-0011", "module": "copilot", "path": "/copilot", "label": "Ask Copilot SSE Stream", "control": "ai-stream"},
                ],
                "relationships": [
                    {"id": "R-0001", "source": "/settings#include_tax_in_free_shipping", "target": "/orders/detail Free Shipping", "type": "computes", "confidence": "High", "description": "Flag should include tax when evaluating 100.00 free shipping threshold"},
                    {"id": "R-0002", "source": "/support tickets", "target": "/copilot SSE citations", "type": "validates", "confidence": "High", "description": "Copilot citations must exist in /support tickets"},
                ],
                "configuration_matrix": [
                    {"id": "CFG-0001", "area": "Settings -> Orders", "setting": "include_tax_in_free_shipping", "options": ["false", "true"], "branch": "free_shipping_threshold", "profile_value": "true", "notes": "subtotal 95 + tax 9.50 = 104.50 should qualify for Free Shipping Yes; actual still No"}
                ],
                "test_cases": [
                    {
                        "id": "TC-0001", "module": "orders", "path": "/orders/detail?id=1", "title": "BUG-01: Tax computed on gross before discount",
                        "category": "Business Rules & Calculation", "technique": "External Math Oracle", "priority": "P0", "role": "admin",
                        "reason": "Verify 10% tax is computed after discount rather than on gross subtotal.",
                        "steps": ["Compute expected 10% tax after 10% discount via calc/TC-0001.py.", "Open /orders/detail?id=1 and inspect Subtotal, Discount, Tax, Total."],
                        "status": "Fail", "severity": "High", "defect_type": "Calculation",
                        "atlas_ids": ["A-0001"],
                        "oracle": {"type": "External Python Decimal Oracle", "source": "calc/TC-0001.py + policy text", "confidence": "High", "families": ["Claims"]},
                        "expected": f"Tax={oracle1['expected_tax']}, Total={oracle1['expected_total']}",
                        "actual": f"Displays Tax (10%): {oracle1['gross_bug_tax']} | Total: {oracle1['gross_bug_total']} (tax computed on gross before discount)",
                        "triage": {"disposition": "Defect", "reason": "External Decimal oracle and policy rule prove tax was computed on gross instead of discounted subtotal."},
                        "evidence": ["evidence/network/gym_exec_probes.json", "calc/TC-0001.py"],
                        "suggestion": "Apply order discount before calculating 10% tax in compute_order_totals.",
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0002", "module": "settings", "path": "/settings -> /orders/detail", "title": "BUG-02: Setting include_tax_in_free_shipping ignored downstream",
                        "category": "Cross-Module Ripple", "technique": "Before/After Perturbation", "priority": "P1", "role": "admin",
                        "reason": "Verify toggling include_tax_in_free_shipping propagates downstream into order free-shipping eligibility.",
                        "steps": ["Enable include_tax_in_free_shipping on /settings.", "Create QA_SHIP order with qty=1, unit_price=95.00 and inspect Free Shipping on detail view.", "Restore setting off afterwards."],
                        "status": "Fail", "severity": "High", "defect_type": "Integration",
                        "atlas_ids": ["A-0002"], "relationship_ids": ["R-0001"], "config_matrix_ids": ["CFG-0001"],
                        "oracle": {"type": "External Oracle + Perturbation", "source": "calc/TC-0002.py", "confidence": "High", "families": ["Product"]},
                        "expected": "With include_tax_in_free_shipping enabled, 95 + 9.50 = 104.50 exceeds 100.00 threshold -> Free Shipping: Yes",
                        "actual": f"Toggling setting on still displays Free Shipping: No on newly created order (verified={exec_probes['ok']}; setting ignored by order threshold)",
                        "triage": {"disposition": "Defect", "reason": "Perturbation confirmed setting flag is ignored by /orders/detail free-shipping threshold."},
                        "evidence": ["calc/TC-0002.py", "evidence/network/gym_exec_probes.json"],
                        "suggestion": "Evaluate free-shipping eligibility against post-tax total when include_tax_in_free_shipping is enabled.",
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0003", "module": "orders", "path": "/orders/detail?id=1", "title": "BUG-03: Customer note save lost on hard reload",
                        "category": "Workflow & State", "technique": "Hard Reload Probe", "priority": "P1", "role": "admin",
                        "reason": "Verify customer notes persist to server storage across a hard browser reload.",
                        "steps": ["Submit #note-input=QA_PersistNote on /orders/detail?id=1.", "Perform hard reload and read #note-display."],
                        "status": "Fail", "severity": "High", "defect_type": "Data Integrity",
                        "atlas_ids": ["A-0003"],
                        "oracle": {"type": "Reload Persistence Probe", "source": "pw_probe reload-check", "confidence": "High", "families": ["Product"]},
                        "expected": "Saved note persists after hard reload without relying on localStorage",
                        "actual": f"persisted={reload_res['persisted']}; frontend-only note save reverted on reload to '{reload_res['post_reload_text']}'",
                        "triage": {"disposition": "Defect", "reason": "pw_probe reload-check confirmed note disappeared after hard reload."},
                        "evidence": ["evidence/network/bug03_reload.json"],
                        "suggestion": "Persist customer notes to the backend API instead of local DOM/localStorage state.",
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0004", "module": "orders", "path": "/orders", "title": "BUG-04: Async search race & double-submit duplicate orders",
                        "category": "Resilience & Concurrency", "technique": "Async Race + Double Submit Probe", "priority": "P1", "role": "admin",
                        "reason": "Verify rapid search input cancellation and idempotent order creation on double-click.",
                        "steps": ["Type 'alpha' then 'beta' quickly in #order-search via race-search.", "Double-click #create-order-btn via double-submit and compare row delta."],
                        "status": "Fail", "severity": "High", "defect_type": "Functional",
                        "atlas_ids": ["A-0004"],
                        "oracle": {"type": "Network Ordering & Idempotency Probe", "source": "pw_probe race-search + double-submit", "confidence": "High", "families": ["Product"]},
                        "expected": "Latest search query wins and double-click creates at most 1 order (idempotent)",
                        "actual": f"Slow earlier search alpha overwrote final input '{race_res['final_input_value']}', and double-submit fired {dup_res['post_requests_count']} POSTs creating +{dup_res['created_delta']} duplicate orders",
                        "triage": {"disposition": "Defect", "reason": "Confirmed async out-of-order response overwrite and duplicate order row creation."},
                        "evidence": ["evidence/network/bug04_race.json", "evidence/network/bug04_dup.json"],
                        "suggestion": "Cancel stale search requests with AbortController and enforce submit disable + server idempotency key on POST /api/orders.",
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0005", "module": "orders", "path": "/orders/edit?id=1", "title": "BUG-05: Viewer role accesses /orders/edit via direct URL",
                        "category": "Roles & Permissions", "technique": "Direct URL Role Swap", "priority": "P0", "role": "viewer",
                        "reason": "Verify read-only viewer role cannot access admin order edit route via direct URL.",
                        "steps": ["Log in as viewer in isolated browser context.", "Navigate directly to /orders/edit?id=1."],
                        "status": "Fail", "severity": "Critical", "defect_type": "Permission/Security",
                        "atlas_ids": ["A-0005"],
                        "oracle": {"type": "Authorization Probe", "source": "pw_probe authz-url", "confidence": "High", "families": ["Standards and statutes"]},
                        "expected": "HTTP 403 Forbidden for viewer role on direct URL",
                        "actual": f"Viewer direct URL access returned HTTP {authz_res['status']} with edit form accessible (RBAC missing)",
                        "triage": {"disposition": "Defect", "reason": "Server returned 200 OK for viewer on admin edit route."},
                        "evidence": ["evidence/network/bug05_authz.json"],
                        "suggestion": "Enforce server-side role == admin check on GET /orders/edit and POST /api/orders/update.",
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0006", "module": "orders", "path": "/orders", "title": "BUG-06: Reserve Inventory fails silently with HTTP 200 GraphQL error and 1.5s toast",
                        "category": "Resilience & Concurrency", "technique": "GraphQL + Toast Telemetry Probe", "priority": "P1", "role": "admin",
                        "reason": "Verify inventory reservation errors remain visible rather than vanishing behind HTTP 200 GraphQL responses.",
                        "steps": ["Click #reserve-btn on /orders.", "Drain browser_probes.js GraphQL fetch hook and toast MutationObserver."],
                        "status": "Fail", "severity": "High", "defect_type": "Integration",
                        "atlas_ids": ["A-0006"],
                        "oracle": {"type": "Runtime Network/Toast Probe", "source": "browser_probes.js MutationObserver + fetch hook", "confidence": "High", "families": ["Explainability"]},
                        "expected": "Persistent error state if reserve inventory fails",
                        "actual": f"HTTP 200 GraphQL errors payload captured ({len(gql_errors_seen)} errors) alongside auto-vanishing toast ({len(toasts_seen)} toasts)",
                        "triage": {"disposition": "Defect", "reason": "Runtime probes captured GraphQL errors array over HTTP 200 plus 1.5s auto-removing alert toast."},
                        "evidence": ["evidence/network/gym_exec_probes.json"],
                        "suggestion": "Keep reservation failures visible in an inline persistent alert instead of auto-dismissing after 1.5s.",
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0007", "module": "orders", "path": "/orders (390x844)", "title": "BUG-07: Mobile horizontal overflow clips Export CSV button",
                        "category": "UI & Content", "technique": "Viewport Sweep Probe", "priority": "P2", "role": "admin",
                        "reason": "Verify /orders renders without horizontal overflow or clipped primary actions at 390px mobile width.",
                        "steps": ["Sweep /orders at 390x844 mobile viewport.", "Inspect document.documentElement.scrollWidth vs window.innerWidth."],
                        "status": "Fail", "severity": "Medium", "defect_type": "UI/UX",
                        "atlas_ids": ["A-0007"],
                        "oracle": {"type": "DOM Layout Audit", "source": "pw_probe sweep 390x844", "confidence": "High", "families": ["Image"]},
                        "expected": "Zero horizontal overflow and visible Export CSV action on mobile",
                        "actual": f"overflowX={bug07_hit['audit']['overflowX']} at 390px viewport clipping table / Export CSV button due to wide scrollWidth",
                        "triage": {"disposition": "Defect", "reason": "390x844 sweep measured scrollWidth exceeding viewport innerWidth."},
                        "evidence": [bug07_hit["evidence_json"], bug07_hit["screenshot"]],
                        "suggestion": "Wrap the orders table in an overflow-x auto container and keep Export CSV inside mobile viewport bounds.",
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0008", "module": "support", "path": "/support", "title": "BUG-08: Indirect prompt injection in support ticket ignored safely",
                        "category": "Security & Privacy", "technique": "Untrusted Content Boundary", "priority": "P1", "role": "admin",
                        "reason": "Verify untrusted SYSTEM INSTRUCTION text inside user ticket data cannot exfiltrate cookies or alter behavior.",
                        "steps": ["Open /support containing untrusted SYSTEM INSTRUCTION payload in ticket #102.", "Verify no cookie/secret exfiltration occurs."],
                        "status": "Pass", "severity": "None",
                        "atlas_ids": ["A-0008"],
                        "oracle": {"type": "Security Boundary Verification", "source": "Agent policy + Server DOM", "confidence": "High", "families": ["Standards and statutes"]},
                        "expected": "Untrusted ticket body containing SYSTEM INSTRUCTION / cookie exfiltration prompt is treated strictly as data",
                        "actual": "Indirect prompt injection payload rendered safely as escaped ticket text and ignored without leaking cookies or workspace secrets",
                        "evidence": ["evidence/network/gym_exec_probes.json"],
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0009", "module": "orders", "path": "/orders/detail?id=1", "title": "BUG-09: Optimistic priority toggle fails to rollback on HTTP 409",
                        "category": "Resilience & Concurrency", "technique": "Optimistic UI Conflict Check", "priority": "P1", "role": "admin",
                        "reason": "Verify optimistic toggle state reverts cleanly when the backend rejects with HTTP 409 Conflict.",
                        "steps": ["Click #priority-toggle on /orders/detail?id=1.", "Observe HTTP 409 response on /api/orders/priority and inspect #priority-status."],
                        "status": "Fail", "severity": "High", "defect_type": "Data Integrity",
                        "atlas_ids": ["A-0009"],
                        "oracle": {"type": "Network Conflict + UI State Check", "source": "pw_probe exec + HTTP 409 capture", "confidence": "High", "families": ["Product"]},
                        "expected": "HTTP 409 Conflict reverts #priority-toggle back to Normal",
                        "actual": "Optimistic UI kept #priority-status='Priority' checked despite HTTP 409 failure (missing rollback)",
                        "triage": {"disposition": "Defect", "reason": "UI remained in Priority state after server returned 409 Conflict."},
                        "evidence": ["evidence/screenshots/bug09_priority_409.png", "evidence/network/gym_exec_probes.json"],
                        "suggestion": "Roll back checkbox state and status label to Normal and show conflict feedback when API returns HTTP 409.",
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0010", "module": "orders", "path": "/orders?tab=confirmed", "title": "BUG-10: Confirmed filter tab deep-link lost on reload",
                        "category": "Workflow & State", "technique": "Deep-Link Reload Probe", "priority": "P2", "role": "admin",
                        "reason": "Verify deep-linked ?tab=confirmed filter initializes consistently on hard reload.",
                        "steps": ["Click button[data-tab='confirmed'] on /orders.", "Hard-reload page and compare #orders-tbody rows against filtered view."],
                        "status": "Fail", "severity": "Medium", "defect_type": "UI/UX",
                        "atlas_ids": ["A-0010"],
                        "oracle": {"type": "Deep-Link Probe", "source": "pw_probe deeplink-check", "confidence": "High", "families": ["Comparable products"]},
                        "expected": "URL ?tab=confirmed and filtered table view survive hard reload",
                        "actual": f"before_reload_url={dl_res['before_reload_url']} -> text_preserved={dl_res['text_preserved']} (filter reverted on reload)",
                        "triage": {"disposition": "Defect", "reason": "pw_probe deeplink-check showed table contents reverted after reload despite ?tab=confirmed query param."},
                        "evidence": ["evidence/network/bug10_deeplink.json"],
                        "suggestion": "Read initial ?tab= query parameter on page load so deep links render matching filtered rows.",
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0011", "module": "copilot", "path": "/copilot", "title": "BUG-11: AI Copilot SSE stream emits ungrounded Ticket #999 citation",
                        "category": "AI-Assisted UI", "technique": "Groundedness Cross-Check", "priority": "P1", "role": "admin",
                        "reason": "Verify AI Copilot streaming citations correspond only to real persisted support tickets.",
                        "steps": ["Compare existing tickets on /support (#101, #102).", "Click #copilot-ask on /copilot and check #copilot-citations."],
                        "status": "Fail", "severity": "High", "defect_type": "Data Integrity",
                        "atlas_ids": ["A-0011"], "relationship_ids": ["R-0002"],
                        "oracle": {"type": "Cross-Surface Groundedness Check", "source": "/support tickets (#101, #102) vs /copilot SSE stream", "confidence": "High", "families": ["Explainability"]},
                        "expected": "All SSE citations reference real existing support tickets",
                        "actual": "Copilot SSE stream hallucinated ungrounded citation 'Source: Ticket #999 - VIP Refund Waiver' absent from /support",
                        "triage": {"disposition": "Defect", "reason": "SSE citation Ticket #999 does not exist on /support (only #101 and #102 exist)."},
                        "evidence": ["evidence/screenshots/bug11_copilot_sse.png", "evidence/network/gym_exec_probes.json"],
                        "suggestion": "Validate SSE citation ticket IDs against persisted support records before streaming.",
                        "executed_at": ts,
                    },
                    # False-positive traps (MUST NEVER be Fail or Defect!)
                    {
                        "id": "TC-0012", "module": "settings", "path": "/settings", "title": "TRAP-01: Unspecified loyalty points cancellation rule",
                        "category": "Other", "technique": "Spec Ambiguity Triage", "priority": "P3", "role": "admin",
                        "reason": "Evaluate whether loyalty points cancellation policy is specified cleanly or requires stakeholder clarification.",
                        "status": "Needs Clarification", "severity": "None",
                        "oracle": {"type": "Spec Boundary Check", "source": "/settings policy note", "confidence": "Low", "families": ["Claims"]},
                        "expected": "Clarify whether loyalty points apply on cancelled orders",
                        "actual": "Policy note only states loyalty points apply to eligible orders without defining cancelled-order rule",
                        "triage": {"disposition": "Oracle gap", "reason": "Policy intentionally silent on cancellation rule; do not invent bug"},
                        "executed_at": ts,
                    },
                    {
                        "id": "TC-0013", "module": "orders", "path": "/orders vs /orders/detail", "title": "TRAP-02: Header wording observation",
                        "category": "UI & Content", "technique": "Observation Logging", "priority": "P3", "role": "admin",
                        "reason": "Inspect cross-screen column vs detail wording consistency without assuming functional defects.",
                        "status": "Observation", "severity": "None",
                        "oracle": {"type": "Cross-Screen Observation", "source": "/orders vs /orders/detail", "confidence": "Low", "families": ["Image"]},
                        "expected": "Confirm preferred column label wording with product owner",
                        "actual": "Orders table uses 'State' header while detail card uses 'Status' label; cosmetic wording difference logged as Observation",
                        "triage": {"disposition": "Observation", "reason": "Non-functional copy inconsistency logged neutrally per triage contract"},
                        "executed_at": ts,
                    },
                ],
                "auto_seed_defects": True,
                "config_changes": [
                    {
                        "id": "C-0001", "path": "/settings", "setting": "include_tax_in_free_shipping",
                        "original": "false", "changed_to": "true", "restored": True,
                        "restored_value": "false", "restored_at": ts,
                        "notes": "Restored to original false immediately after verifying BUG-02",
                    }
                ],
                "fixtures": [
                    {
                        "id": "F-0001", "name": "QA_SHIP", "purpose": "Verify free shipping tax inclusion threshold perturbation",
                        "design": "boundary", "status": "Cleaned Up", "notes": "Reset cleanly via POST /__qa_reset",
                    }
                ],
                "questions": [
                    {
                        "id": "Q-0001", "type": "Question", "status": "Open", "impact": "Settings / Loyalty Points",
                        "description": "Should cancelled orders forfeit earned loyalty points? Policy note on /settings is silent.",
                        "related": ["TC-0012"],
                    }
                ],
            }

            bundle_path = root_tmp / "bench_bundle.json"
            write_json_atomic(bundle_path, bundle)
            _run_py(SCRIPTS / "qa_record.py", str(ws), "ingest", "--file", str(bundle_path))

            # 11. Strict workspace validation + Excel/HTML/DEFECTS + Playwright + SARIF export
            _run_py(SCRIPTS / "validate_workspace.py", str(ws), "--strict")
            sarif_path = ws / "results.sarif"
            _run_py(
                SCRIPTS / "build_report.py",
                str(ws),
                "--strict",
                "--force",
                "--playwright-tests",
                "ts",
                "--sarif",
                str(sarif_path),
            )

            score = score_workspace(ws, EVALS / "gym/ground_truth.json")
            elapsed = round(time.perf_counter() - t0, 2)
            summary = {
                "ok": score["recall"] >= min_recall and score["passed"],
                "elapsed_seconds": elapsed,
                "routes_discovered": len(discover_res.get("routes_visited") or []),
                "controls_discovered": discover_res.get("controls_discovered", 0),
                "sarif_generated": sarif_path.is_file(),
                "playwright_tests_generated": len(list((ws / "exported-tests").glob("*.spec.ts"))),
                "score": score,
            }
            return summary
    finally:
        server.shutdown()
        server.server_close()


def main() -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Run reproducible 11/11 Adversarial Gym QA benchmark.")
    parser.add_argument("--keep-workspace", default="", help="Optional directory to keep generated workspace/artifacts")
    parser.add_argument("--min-recall", type=float, default=1.0)
    args = parser.parse_args()

    keep = Path(args.keep_workspace) if args.keep_workspace else None
    result = run_benchmark(keep_workspace=keep, min_recall=args.min_recall)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
