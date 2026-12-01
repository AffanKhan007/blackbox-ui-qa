#!/usr/bin/env python3
"""Export runnable Playwright regression tests (.spec.ts / .py) and SARIF 2.1.0 diagnostics.

Pure Python stdlib module. Generates executable Playwright CI test skeletons directly
from reproduced workspace defects/cases and recorded pw_probe exec traces, plus SARIF
results for GitHub Code Scanning and VS Code SARIF Viewer.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from qa_common import (
    as_list,
    as_text,
    configure_utf8_stdio,
    load_workspace,
    oracle_text,
    read_json,
    write_json_atomic,
)

SEVERITY_TO_SARIF_LEVEL = {
    "Critical": "error",
    "High": "error",
    "Medium": "warning",
    "Low": "note",
    "Enhancement": "note",
}


def _js_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _py_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _ts_locator(target: str) -> str:
    if target.startswith("role="):
        body = target[5:]
        if "[name=" in body:
            role_part, name_part = body.split("[name=", 1)
            name_val = name_part.rstrip("]").strip().strip("\"'")
            return f"page.getByRole({_js_str(role_part.strip())}, {{ name: {_js_str(name_val)} }})"
        return f"page.getByRole({_js_str(body.strip())})"
    if target.startswith("label="):
        return f"page.getByLabel({_js_str(target[6:])})"
    if target.startswith("placeholder="):
        return f"page.getByPlaceholder({_js_str(target[12:])})"
    if target.startswith("text="):
        return f"page.getByText({_js_str(target[5:])})"
    if target.startswith("testid="):
        return f"page.getByTestId({_js_str(target[7:])})"
    sel = target[4:] if target.startswith("css=") else target
    return f"page.locator({_js_str(sel)})"


def _py_locator(target: str) -> str:
    if target.startswith("role="):
        body = target[5:]
        if "[name=" in body:
            role_part, name_part = body.split("[name=", 1)
            name_val = name_part.rstrip("]").strip().strip("\"'")
            return f"page.get_by_role({_py_str(role_part.strip())}, name={_py_str(name_val)})"
        return f"page.get_by_role({_py_str(body.strip())})"
    if target.startswith("label="):
        return f"page.get_by_label({_py_str(target[6:])})"
    if target.startswith("placeholder="):
        return f"page.get_by_placeholder({_py_str(target[12:])})"
    if target.startswith("text="):
        return f"page.get_by_text({_py_str(target[5:])})"
    if target.startswith("testid="):
        return f"page.get_by_test_id({_py_str(target[7:])})"
    sel = target[4:] if target.startswith("css=") else target
    return f"page.locator({_py_str(sel)})"


def _find_exec_steps(workspace: Path, case: dict) -> list[dict]:
    """Return recorded pw_probe exec steps from workspace-relative JSON evidence, if present."""
    for item in as_list(case.get("evidence")):
        raw_p = as_text(item.get("path") or item.get("file") if isinstance(item, dict) else item)
        if not raw_p.endswith(".json"):
            continue
        p = (workspace / raw_p).resolve()
        try:
            p.relative_to(workspace.resolve())
        except ValueError:
            continue
        if not p.is_file():
            continue
        data, err = read_json(p)
        if not err and isinstance(data, dict) and data.get("command") == "exec" and isinstance(data.get("steps"), list):
            return data["steps"]
    return []


def _render_ts_steps(steps: list[dict], indent: str = "    ") -> list[str]:
    """Compile recorded pw_probe exec steps into Playwright TypeScript statements."""
    lines: list[str] = []
    for st in steps:
        act = as_text(st.get("action")).lower()
        if act == "goto" and st.get("url"):
            lines.append(f"{indent}await page.goto({_js_str(as_text(st['url']))});")
        elif act == "fill" and st.get("selector"):
            lines.append(f"{indent}await {_ts_locator(as_text(st['selector']))}.fill({_js_str(as_text(st.get('value')))});")
        elif act == "click" and st.get("selector"):
            lines.append(f"{indent}await {_ts_locator(as_text(st['selector']))}.first().click();")
        elif act == "select" and st.get("selector"):
            lines.append(f"{indent}await {_ts_locator(as_text(st['selector']))}.selectOption({_js_str(as_text(st.get('value')))});")
        elif act == "check" and st.get("selector"):
            lines.append(f"{indent}await {_ts_locator(as_text(st['selector']))}.check();")
        elif act == "reload":
            lines.append(f"{indent}await page.reload();")
        elif act == "assert_text" and st.get("selector"):
            loc = _ts_locator(as_text(st["selector"]))
            if st.get("actual"):
                lines.append(f"{indent}// Recorded runtime text; update to expected oracle before enabling:")
                lines.append(f"{indent}await expect({loc}.first()).toBeVisible();")
        elif act == "assert_visible" and st.get("selector"):
            lines.append(f"{indent}await expect({_ts_locator(as_text(st['selector']))}.first()).toBeVisible();")
        elif act == "assert_url" and st.get("url"):
            url_base = as_text(st["url"]).split("?")[0]
            lines.append(f"{indent}await expect(page).toHaveURL(new RegExp({_js_str(url_base)}));")
    return lines


def _render_py_steps(steps: list[dict], indent: str = "    ") -> list[str]:
    """Compile recorded pw_probe exec steps into synchronous Playwright Python statements."""
    lines: list[str] = []
    for st in steps:
        act = as_text(st.get("action")).lower()
        if act == "goto" and st.get("url"):
            lines.append(f"{indent}page.goto({_py_str(as_text(st['url']))})")
        elif act == "fill" and st.get("selector"):
            lines.append(f"{indent}{_py_locator(as_text(st['selector']))}.fill({_py_str(as_text(st.get('value')))})")
        elif act == "click" and st.get("selector"):
            lines.append(f"{indent}{_py_locator(as_text(st['selector']))}.first.click()")
        elif act == "select" and st.get("selector"):
            lines.append(f"{indent}{_py_locator(as_text(st['selector']))}.select_option({_py_str(as_text(st.get('value')))})")
        elif act == "check" and st.get("selector"):
            lines.append(f"{indent}{_py_locator(as_text(st['selector']))}.check()")
        elif act == "reload":
            lines.append(f"{indent}page.reload()")
        elif act == "assert_visible" and st.get("selector"):
            lines.append(f"{indent}assert {_py_locator(as_text(st['selector']))}.first.is_visible()")
    return lines


def export_playwright_tests(loaded: dict, out_dir: Path, fmt: str = "ts") -> list[Path]:
    """Generate runnable TypeScript (.spec.ts) and/or Python Playwright regression tests."""
    ws = Path(loaded["workspace"]).resolve()
    meta = loaded.get("meta") or {}
    base_url = as_text(meta.get("url")) or "http://127.0.0.1:3000"
    cases = [c for c in loaded.get("test_cases") or [] if isinstance(c, dict)]
    defects_by_tc: dict[str, list[dict]] = {}
    for d in loaded.get("defects") or []:
        if isinstance(d, dict):
            for tid in as_list(d.get("test_case_ids")):
                defects_by_tc.setdefault(as_text(tid), []).append(d)

    targets = [c for c in cases if as_text(c.get("status")) == "Fail"] or [
        c for c in cases if as_text(c.get("status")) == "Pass"
    ]
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []

    if fmt in ("ts", "both"):
        ts_lines = [
            "import { test, expect } from '@playwright/test';",
            "",
            f"// Auto-exported by blackbox-ui-qa from {as_text(meta.get('app')) or 'application'} QA workspace.",
            "// Review auth setup and refine assertions against expected business oracles before enabling in CI.",
            f"const BASE_URL = process.env.QA_BASE_URL || {_js_str(base_url)};",
            "",
            "test.describe('blackbox-ui-qa regressions', () => {",
        ]
        for c in targets:
            cid = as_text(c.get("id"))
            title = as_text(c.get("title"))
            linked = defects_by_tc.get(cid, [])
            def_label = f"[{as_text(linked[0].get('id'))}] " if linked else ""
            exec_steps = _find_exec_steps(ws, c)
            ts_lines.append(f"  test({_js_str(f'{def_label}{cid}: {title}')}, async ({{ page }}) => {{")
            ts_lines.append(f"    // Module: {as_text(c.get('module'))} | Role: {as_text(c.get('role')) or 'default'}")
            ts_lines.append(f"    // Oracle: {oracle_text(c.get('oracle')) or 'User/in-app rule'}")
            ts_lines.append(f"    // Expected: {as_text(c.get('expected'))}")
            ts_lines.append(f"    // Observed: {as_text(c.get('actual'))}")
            ts_lines.append("    const runtimeErrors: string[] = [];")
            ts_lines.append("    page.on('pageerror', (e) => runtimeErrors.push(e.message));")
            if exec_steps:
                ts_lines.extend(_render_ts_steps(exec_steps))
            else:
                ts_lines.append("    await page.goto(BASE_URL);")
                for idx, step in enumerate(as_list(c.get("steps")), 1):
                    ts_lines.append(f"    // Step {idx}: {as_text(step)}")
                ts_lines.append("    test.fixme(true, 'Fill concrete interactive locators and expected oracle assertion');")
            ts_lines.append("    expect(runtimeErrors).toEqual([]);")
            ts_lines.append("  });")
            ts_lines.append("")
        ts_lines.append("});")
        ts_path = out_dir / "qa_regressions.spec.ts"
        ts_path.write_text("\n".join(ts_lines) + "\n", encoding="utf-8")
        written.append(ts_path)

    if fmt in ("py", "both"):
        py_lines = [
            "import os",
            "from playwright.sync_api import Page",
            "",
            f"# Auto-exported by blackbox-ui-qa from {as_text(meta.get('app')) or 'application'} QA workspace.",
            f"BASE_URL = os.environ.get('QA_BASE_URL', {_py_str(base_url)})",
            "",
        ]
        for c in targets:
            cid = as_text(c.get("id")).lower().replace("-", "_")
            title = as_text(c.get("title"))
            exec_steps = _find_exec_steps(ws, c)
            py_lines.append(f"def test_{cid}(page: Page) -> None:")
            py_lines.append(f"    \"\"\"{title} | Expected: {as_text(c.get('expected'))}\"\"\"")
            py_lines.append("    page_errors: list[str] = []")
            py_lines.append("    page.on('pageerror', lambda e: page_errors.append(str(e)))")
            if exec_steps:
                py_lines.extend(_render_py_steps(exec_steps))
            else:
                py_lines.append("    page.goto(BASE_URL)")
                for idx, step in enumerate(as_list(c.get("steps")), 1):
                    py_lines.append(f"    # Step {idx}: {as_text(step)}")
            py_lines.append("    assert page_errors == []")
            py_lines.append("")
        py_path = out_dir / "test_qa_regressions.py"
        py_path.write_text("\n".join(py_lines) + "\n", encoding="utf-8")
        written.append(py_path)

    return written


def export_sarif(loaded: dict, out_path: Path) -> Path:
    """Export confirmed workspace defects into SARIF 2.1.0 JSON for GitHub Security / VS Code."""
    meta = loaded.get("meta") or {}
    defects = [d for d in loaded.get("defects") or [] if isinstance(d, dict)]
    rules: dict[str, dict[str, Any]] = {}
    results: list[dict[str, Any]] = []

    for d in defects:
        did = as_text(d.get("id"))
        dtype = as_text(d.get("type")) or "Functional"
        rule_id = f"BBQA-{dtype.upper().replace('/', '-').replace(' ', '-')}"
        sev = as_text(d.get("severity")) or "Medium"
        level = SEVERITY_TO_SARIF_LEVEL.get(sev, "warning")

        if rule_id not in rules:
            rules[rule_id] = {
                "id": rule_id,
                "name": f"BlackboxUIQA{dtype.replace('/', '').replace(' ', '')}",
                "shortDescription": {"text": f"UI Black-Box {dtype} Defect"},
            }

        ev_list = [as_text(e) for e in as_list(d.get("evidence")) if as_text(e)]
        artifact_uri = ev_list[0] if ev_list else "06-defects.json"
        msg = (
            f"[{did}] ({sev}) {as_text(d.get('title'))} — "
            f"Expected: {as_text(d.get('expected'))} | Actual: {as_text(d.get('actual'))}. "
            f"Suggested fix: {as_text(d.get('suggestion'))}"
        )
        results.append(
            {
                "ruleId": rule_id,
                "level": level,
                "message": {"text": msg},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": artifact_uri, "uriBaseId": "%SRCROOT%"},
                            "region": {"startLine": 1},
                        }
                    }
                ],
                "properties": {
                    "defect_id": did,
                    "severity": sev,
                    "module": as_text(d.get("module")),
                    "path": as_text(d.get("path")),
                    "url": as_text(meta.get("url")),
                    "test_case_ids": as_list(d.get("test_case_ids")),
                    "steps": as_list(d.get("steps")),
                    "suggestion": as_text(d.get("suggestion")),
                },
            }
        )

    sarif_doc = {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "blackbox-ui-qa",
                        "informationUri": "https://github.com/AffanKhan007/blackbox-ui-qa",
                        "rules": list(rules.values()),
                    }
                },
                "results": results,
            }
        ],
    }
    write_json_atomic(out_path, sarif_doc)
    return out_path


def main() -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description="Export Playwright tests and/or SARIF 2.1.0 from a workspace.")
    parser.add_argument("workspace", help="Workspace directory")
    parser.add_argument("--playwright-tests", choices=["ts", "py", "both"], default="")
    parser.add_argument("--tests-dir", default="", help="Output directory for exported Playwright tests")
    parser.add_argument("--sarif", default="", help="Output path for SARIF 2.1.0 report")
    args = parser.parse_args()

    ws = Path(args.workspace).expanduser().resolve()
    if not ws.is_dir():
        print(f"ERROR: Workspace not found: {ws}", file=sys.stderr)
        return 1

    loaded = load_workspace(ws)
    if args.playwright_tests:
        out_dir = Path(args.tests_dir).expanduser().resolve() if args.tests_dir else ws / "exported-tests"
        for p in export_playwright_tests(loaded, out_dir, fmt=args.playwright_tests):
            print(f"Playwright test written: {p}")
    if args.sarif:
        sarif_path = export_sarif(loaded, Path(args.sarif).expanduser().resolve())
        print(f"SARIF written: {sarif_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
