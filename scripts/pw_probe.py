#!/usr/bin/env python3
"""Optional deterministic Playwright probe runner for blackbox-ui-qa workspaces.

Requires Playwright only when invoked (`pip install playwright && playwright install chromium`).
Automatically injects scripts/browser_probes.js via addInitScript, enforces
run_contract.authorized_origins and staging_confirmed, and redacts saved telemetry.
"""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

from qa_common import (
    as_list,
    as_text,
    configure_utf8_stdio,
    read_json,
    redact_text,
    slugify,
    write_json_atomic,
)

PROBE_JS_PATH = Path(__file__).with_name("browser_probes.js")


def _load_meta(workspace: Path) -> dict:
    meta, err = read_json(workspace / "meta.json")
    if err or not isinstance(meta, dict):
        raise SystemExit(f"ERROR: Cannot load meta.json in {workspace}: {err or 'invalid object'}")
    return meta


def _check_origin(url: str, authorized_origins: list[str]) -> None:
    if not authorized_origins:
        return
    parsed = urlparse(url)
    origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    allowed = {f"{urlparse(o).scheme}://{urlparse(o).netloc}".lower() for o in authorized_origins if o}
    if origin not in allowed:
        raise SystemExit(f"ERROR: Target URL origin '{origin}' is outside run_contract.authorized_origins {sorted(allowed)}.")


def _require_staging(meta: dict, action: str) -> None:
    if meta.get("staging_confirmed") is not True:
        raise SystemExit(f"ERROR: Refusing mutating probe '{action}' because meta.json staging_confirmed is not true.")


def _parse_viewport(text: str) -> dict[str, int]:
    w, h = text.lower().split("x", 1)
    return {"width": int(w), "height": int(h)}


_LOCATOR_PREFIXES = ("role=", "label=", "placeholder=", "text=", "testid=", "css=")


def _parse_fill(pair: str) -> tuple[str, str]:
    """Split selector=value at the first '=' outside prefixes, brackets, and quotes."""
    start = 0
    for pref in _LOCATOR_PREFIXES:
        if pair.startswith(pref):
            start = len(pref)
            break
    depth = 0
    quote = ""
    for idx in range(start, len(pair)):
        ch = pair[idx]
        if quote:
            if ch == quote and (idx == 0 or pair[idx - 1] != "\\"):
                quote = ""
        elif ch in ("'", '"'):
            quote = ch
        elif ch in ("[", "("):
            depth += 1
        elif ch in ("]", ")") and depth > 0:
            depth -= 1
        elif ch == "=" and depth == 0:
            return pair[:idx], pair[idx + 1 :]
    raise SystemExit(f"ERROR: --fill expects selector=value, got '{pair}'.")


def _locate(page, target: str):
    """Resolve CSS or semantic locator syntax (role=, label=, placeholder=, text=, testid=, css=)."""
    if target.startswith("role="):
        body = target[5:]
        if "[name=" in body:
            role_part, name_part = body.split("[name=", 1)
            name_val = name_part.rstrip("]").strip().strip("\"'")
            return page.get_by_role(role_part.strip(), name=name_val)
        return page.get_by_role(body.strip())
    if target.startswith("label="):
        return page.get_by_label(target[6:])
    if target.startswith("placeholder="):
        return page.get_by_placeholder(target[12:])
    if target.startswith("text="):
        return page.get_by_text(target[5:])
    if target.startswith("testid="):
        return page.get_by_test_id(target[7:])
    if target.startswith("css="):
        return page.locator(target[4:])
    return page.locator(target)


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        return [_redact_obj(v) for v in obj]
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if str(k).lower() in ("password", "passwd", "pwd", "token", "authorization", "cookie", "secret"):
                out[k] = "[REDACTED]"
            else:
                out[k] = _redact_obj(v)
        return out
    return obj


def _validate_storage_state(workspace: Path, raw_path: str, *, must_exist: bool = False) -> Path | None:
    if not raw_path:
        return None
    ws_resolved = workspace.resolve()
    state_path = Path(raw_path).expanduser().resolve()
    try:
        state_path.relative_to(ws_resolved)
        inside_ws = True
    except ValueError:
        inside_ws = False
    if inside_ws:
        raise SystemExit(
            f"ERROR: --storage-state path '{state_path}' must reside outside QA workspace '{ws_resolved}' (Rule 5)."
        )
    if must_exist and not state_path.is_file():
        raise SystemExit(f"ERROR: --storage-state file not found: {state_path}")
    return state_path


def _open_context(
    browser,
    meta: dict,
    viewport: dict[str, int] | None = None,
    storage_state: Path | None = None,
):
    vp = viewport or {"width": 1440, "height": 900}
    ctx_kwargs: dict[str, Any] = {"viewport": vp}
    if storage_state is not None:
        ctx_kwargs["storage_state"] = str(storage_state)
    context = browser.new_context(**ctx_kwargs)
    if PROBE_JS_PATH.is_file():
        context.add_init_script(path=str(PROBE_JS_PATH))
    page = context.new_page()
    return context, page


def _login_if_needed(page, args: argparse.Namespace, authorized_origins: list[str]) -> None:
    if not getattr(args, "login_url", ""):
        return
    _check_origin(args.login_url, authorized_origins)
    page.goto(args.login_url, wait_until="domcontentloaded")
    if getattr(args, "user", ""):
        _locate(page, args.user_sel).first.fill(args.user)
    if getattr(args, "password", ""):
        _locate(page, args.pass_sel).first.fill(args.password)
    if getattr(args, "submit_sel", ""):
        _locate(page, args.submit_sel).first.click()
        page.wait_for_load_state("domcontentloaded")
        page.wait_for_timeout(150)


def _url_slug(url: str) -> str:
    parsed = urlparse(url)
    base = slugify(parsed.path.strip("/") or "home")
    extra = f"{parsed.query}#{parsed.fragment}" if parsed.fragment else parsed.query
    if not extra:
        return base
    digest = hashlib.sha1(extra.encode("utf-8")).hexdigest()[:6]
    return f"{base}_{slugify(extra, 'q')[:24]}_{digest}"


def _wait_dom_stable(page, *, settle_ms: int = 350, timeout_ms: int = 5000) -> bool:
    deadline = 0
    prev = None
    while deadline <= timeout_ms:
        cur = page.evaluate(
            "(() => `${location.href}|${(document.body && document.body.innerText ? document.body.innerText : '').slice(0, 600)}`)()"
        )
        if prev is not None and cur == prev:
            return True
        prev = cur
        page.wait_for_timeout(settle_ms)
        deadline += settle_ms
    return False


def _save_probe_artifacts(
    workspace: Path,
    page,
    out_prefix: str,
    payload: dict[str, Any],
    *,
    shot_suffix: str = "",
) -> None:
    if not out_prefix:
        return
    shot_rel = f"evidence/screenshots/{out_prefix}{shot_suffix}.png"
    shot_abs = workspace / shot_rel
    shot_abs.parent.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(shot_abs))
    payload["screenshot"] = shot_rel
    payload["evidence_json"] = _save_evidence_json(workspace, f"evidence/network/{out_prefix}.json", payload)


def _authorized_origins(meta: dict) -> list[str]:
    return [as_text(o) for o in as_list((meta.get("run_contract") or {}).get("authorized_origins")) if as_text(o)]


@contextmanager
def _probe_session(
    workspace: Path,
    meta: dict,
    args: argparse.Namespace,
    p,
    *,
    target_urls: list[str] | None = None,
    viewport: dict[str, int] | None = None,
    raw_state: str | None = None,
    run_login: bool = True,
):
    origins = _authorized_origins(meta)
    state_input = getattr(args, "storage_state", "") if raw_state is None else raw_state
    state_path = _validate_storage_state(workspace, state_input, must_exist=True)
    for url in target_urls or []:
        _check_origin(url, origins)

    browser = p.chromium.launch(headless=not args.headed)
    try:
        context, page = _open_context(browser, meta, viewport=viewport, storage_state=state_path)
        try:
            if run_login:
                _login_if_needed(page, args, origins)
            yield origins, context, page
        finally:
            context.close()
    finally:
        browser.close()


def _drain_and_audit(page) -> dict:
    try:
        telemetry = page.evaluate("window.__QA_DRAIN__ ? window.__QA_DRAIN__() : {}")
    except Exception as exc:
        telemetry = {"error": str(exc)}
    try:
        audit = page.evaluate("window.__QA_AUDIT__ ? window.__QA_AUDIT__() : {}")
    except Exception as exc:
        audit = {"error": str(exc)}
    return _redact_obj({"telemetry": telemetry, "audit": audit})


def _save_evidence_json(workspace: Path, rel_path: str, payload: Any) -> str:
    dest = workspace / rel_path
    write_json_atomic(dest, _redact_obj(payload))
    return rel_path


def cmd_sweep(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    results = []
    with _probe_session(
        workspace, meta, args, p, target_urls=args.url, viewport=_parse_viewport(args.viewport[0])
    ) as (_origins, _ctx, page):
        for u in args.url:
            for vp_str in args.viewport:
                vp = _parse_viewport(vp_str)
                page.set_viewport_size(vp)
                resp = page.goto(u, wait_until="domcontentloaded")
                page.wait_for_timeout(args.wait_ms)
                slug = _url_slug(u)
                shot_rel = f"evidence/screenshots/sweep_{slug}_{vp_str}.png"
                shot_abs = workspace / shot_rel
                shot_abs.parent.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(shot_abs), full_page=False)
                data = _drain_and_audit(page)
                data["url"] = redact_text(page.url)
                data["status"] = resp.status if resp else None
                data["viewport"] = vp_str
                data["screenshot"] = shot_rel
                ev_rel = f"evidence/network/sweep_{slug}_{vp_str}.json"
                _save_evidence_json(workspace, ev_rel, data)
                data["evidence_json"] = ev_rel
                results.append(data)
    return {"ok": True, "command": "sweep", "results": results}


def cmd_race_search(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    with _probe_session(workspace, meta, args, p, target_urls=[args.url]) as (_origins, _ctx, page):
        page.goto(args.url, wait_until="domcontentloaded")
        requests_seen: list[dict] = []
        page.on(
            "response",
            lambda r: requests_seen.append({"url": redact_text(r.url), "status": r.status}),
        )

        locator = _locate(page, args.selector).first
        locator.fill(args.query_a)
        page.wait_for_timeout(args.delay_ms)
        locator.fill(args.query_b)
        page.wait_for_timeout(args.settle_ms)

        input_val = locator.input_value()
        settled_text = ""
        if args.result_selector:
            settled_text = redact_text(_locate(page, args.result_selector).first.inner_text())
        probes = _drain_and_audit(page)
        out = {
            "ok": True,
            "command": "race-search",
            "query_a": args.query_a,
            "query_b": args.query_b,
            "delay_ms": args.delay_ms,
            "final_input_value": input_val,
            "settled_text": settled_text,
            "responses": requests_seen,
            **probes,
        }
        if args.out_prefix:
            out["evidence_json"] = _save_evidence_json(workspace, f"evidence/network/{args.out_prefix}.json", out)
        return out


def cmd_double_submit(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    _require_staging(meta, "double-submit")
    with _probe_session(workspace, meta, args, p, target_urls=[args.url]) as (_origins, _ctx, page):
        page.goto(args.url, wait_until="domcontentloaded")
        before_count = _locate(page, args.count_selector).count() if args.count_selector else None
        for pair in args.fill or []:
            sel, val = _parse_fill(pair)
            _locate(page, sel).first.fill(val)

        post_events: list[dict] = []
        page.on(
            "request",
            lambda req: post_events.append({"method": req.method, "url": redact_text(req.url)})
            if req.method == "POST"
            else None,
        )

        btn = _locate(page, args.submit_selector).first
        # Trigger two back-to-back clicks without awaiting navigation between them
        btn.click(no_wait_after=True)
        btn.click(no_wait_after=True)
        page.wait_for_timeout(args.settle_ms)

        after_count = _locate(page, args.count_selector).count() if args.count_selector else None
        probes = _drain_and_audit(page)
        out = {
            "ok": True,
            "command": "double-submit",
            "final_url": redact_text(page.url),
            "post_requests_count": len(post_events),
            "post_requests": post_events,
            "count_before": before_count,
            "count_after": after_count,
            "created_delta": (after_count - before_count) if (before_count is not None and after_count is not None) else None,
            **probes,
        }
        _save_probe_artifacts(workspace, page, args.out_prefix, out)
        return out


def cmd_reload_check(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    _require_staging(meta, "reload-check")
    with _probe_session(workspace, meta, args, p, target_urls=[args.url]) as (_origins, _ctx, page):
        page.goto(args.url, wait_until="domcontentloaded")
        before_text = redact_text(_locate(page, args.watch_selector).first.inner_text())

        for pair in args.fill or []:
            sel, val = _parse_fill(pair)
            _locate(page, sel).first.fill(val)

        network_during_action: list[dict] = []
        page.on(
            "request",
            lambda req: network_during_action.append({"method": req.method, "url": redact_text(req.url)}),
        )
        _locate(page, args.submit_selector).first.click()
        page.wait_for_timeout(args.settle_ms)
        immediate_text = redact_text(_locate(page, args.watch_selector).first.inner_text())

        page.reload(wait_until="domcontentloaded")
        page.wait_for_timeout(args.settle_ms)
        post_reload_text = redact_text(_locate(page, args.watch_selector).first.inner_text())

        probes = _drain_and_audit(page)
        out = {
            "ok": True,
            "command": "reload-check",
            "before_text": before_text,
            "immediate_text": immediate_text,
            "post_reload_text": post_reload_text,
            "persisted": immediate_text == post_reload_text and immediate_text != before_text,
            "network_requests_during_action": network_during_action,
            **probes,
        }
        if args.out_prefix:
            out["evidence_json"] = _save_evidence_json(workspace, f"evidence/network/{args.out_prefix}.json", out)
        return out


def cmd_authz_url(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    with _probe_session(workspace, meta, args, p, target_urls=[args.target_url]) as (_origins, _ctx, page):
        resp = page.goto(args.target_url, wait_until="domcontentloaded")
        page.wait_for_timeout(args.settle_ms)
        probes = _drain_and_audit(page)
        body_excerpt = redact_text((page.locator("body").inner_text() or "").strip())[:500]
        out = {
            "ok": True,
            "command": "authz-url",
            "role": args.role,
            "target_url": redact_text(args.target_url),
            "final_url": redact_text(page.url),
            "status": resp.status if resp else None,
            "title": redact_text(page.title()),
            "body_excerpt": body_excerpt,
            **probes,
        }
        _save_probe_artifacts(workspace, page, args.out_prefix, out)
        return out


def cmd_save_auth(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    out_path = _validate_storage_state(workspace, args.out, must_exist=False)
    assert out_path is not None
    login_url = args.login_url or args.url
    if not login_url:
        raise SystemExit("ERROR: save-auth requires --login-url (or --url).")

    with _probe_session(workspace, meta, args, p, target_urls=[login_url], run_login=False) as (_origins, context, page):
        page.goto(login_url, wait_until="domcontentloaded")
        if args.user:
            _locate(page, args.user_sel).first.fill(args.user)
        if args.password:
            _locate(page, args.pass_sel).first.fill(args.password)
        for pair in args.fill or []:
            sel, val = _parse_fill(pair)
            _locate(page, sel).first.fill(val)
        if (args.user or args.password) and args.submit_sel:
            _locate(page, args.submit_sel).first.click()
            page.wait_for_load_state("domcontentloaded")
        for sel in args.click or []:
            _locate(page, sel).first.click()
        if args.wait_ms > 0:
            page.wait_for_timeout(args.wait_ms)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        context.storage_state(path=str(out_path))
        return {
            "ok": True,
            "command": "save-auth",
            "storage_state": str(out_path),
            "final_url": redact_text(page.url),
            "cookies_count": len(context.cookies()),
        }


def cmd_deeplink_check(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    with _probe_session(workspace, meta, args, p, target_urls=[args.url]) as (_origins, _ctx, page):
        page.goto(args.url, wait_until="domcontentloaded")
        page.wait_for_timeout(args.settle_ms)
        if args.click:
            _locate(page, args.click).first.click()
            page.wait_for_timeout(args.settle_ms)

        before_url = redact_text(page.url)
        before_text = redact_text(_locate(page, args.watch_selector).first.inner_text())[:800]

        page.reload(wait_until="domcontentloaded")
        page.wait_for_timeout(args.settle_ms)
        after_url = redact_text(page.url)
        after_text = redact_text(_locate(page, args.watch_selector).first.inner_text())[:800]

        url_ok = (args.expected_url_part in after_url) if args.expected_url_part else (after_url == before_url)
        text_preserved = before_text == after_text
        probes = _drain_and_audit(page)
        out = {
            "ok": True,
            "command": "deeplink-check",
            "before_reload_url": before_url,
            "after_reload_url": after_url,
            "url_preserved": url_ok,
            "text_preserved": text_preserved,
            "before_reload_excerpt": before_text[:300],
            "after_reload_excerpt": after_text[:300],
            **probes,
        }
        _save_probe_artifacts(workspace, page, args.out_prefix, out)
        return out


def _load_exec_payload(args: argparse.Namespace) -> dict:
    if args.stdin:
        raw = sys.stdin.read()
    elif args.file:
        raw = Path(args.file).expanduser().read_text(encoding="utf-8")
    else:
        raise SystemExit("ERROR: exec requires --stdin or --file with a JSON plan.")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"ERROR: Invalid JSON for exec: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("steps"), list):
        raise SystemExit("ERROR: exec JSON payload must be an object with a 'steps' array.")
    return payload


def cmd_exec(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    payload = _load_exec_payload(args)
    if payload.get("mutating") is True or any(isinstance(s, dict) and s.get("mutating") for s in payload["steps"]):
        _require_staging(meta, "exec (mutating)")
    raw_state = getattr(args, "storage_state", "") or as_text(payload.get("storage_state"))
    vp = _parse_viewport(as_text(payload.get("viewport")) or "1440x900")
    out_prefix = args.out_prefix or as_text(payload.get("out_prefix"))
    goto_urls = [
        as_text(step.get("url"))
        for step in payload["steps"]
        if isinstance(step, dict) and as_text(step.get("action")).lower() == "goto" and step.get("url")
    ]

    step_logs: list[dict[str, Any]] = []
    ok = True
    failed_reason = ""
    mocked_routes: list[tuple[str, Any]] = []
    offline_active = False
    with _probe_session(
        workspace, meta, args, p, target_urls=goto_urls, viewport=vp, raw_state=raw_state
    ) as (_origins, ctx, page):
        try:
            for idx, step in enumerate(payload["steps"], 1):
                if not isinstance(step, dict) or not as_text(step.get("action")):
                    raise SystemExit(f"ERROR: exec step #{idx} must be an object with 'action'.")
                act = as_text(step["action"]).lower()
                rec: dict[str, Any] = {"step": idx, "action": act, "ok": True}
                try:
                    if act == "goto":
                        resp = page.goto(as_text(step["url"]), wait_until=as_text(step.get("wait_until")) or "domcontentloaded")
                        rec["url"] = redact_text(page.url)
                        rec["status"] = resp.status if resp else None
                    elif act == "fill":
                        _locate(page, as_text(step["selector"])).first.fill(as_text(step.get("value")))
                        rec["selector"] = as_text(step["selector"])
                    elif act == "click":
                        loc = _locate(page, as_text(step["selector"]))
                        (loc.first if step.get("first") else loc).click(no_wait_after=bool(step.get("no_wait_after")))
                        rec["selector"] = as_text(step["selector"])
                    elif act == "select":
                        _locate(page, as_text(step["selector"])).first.select_option(as_text(step.get("value")))
                        rec["selector"] = as_text(step["selector"])
                    elif act == "check":
                        _locate(page, as_text(step["selector"])).first.check()
                        rec["selector"] = as_text(step["selector"])
                    elif act == "uncheck":
                        _locate(page, as_text(step["selector"])).first.uncheck()
                        rec["selector"] = as_text(step["selector"])
                    elif act == "press":
                        target_sel = as_text(step.get("selector"))
                        if target_sel:
                            _locate(page, target_sel).first.press(as_text(step["key"]))
                        else:
                            page.keyboard.press(as_text(step["key"]))
                        rec["key"] = as_text(step["key"])
                    elif act == "wait":
                        ms = int(step.get("ms", 300))
                        page.wait_for_timeout(ms)
                        rec["ms"] = ms
                    elif act == "wait_stable":
                        settle_ms = int(step.get("settle_ms", 350))
                        timeout_ms = int(step.get("timeout_ms", 5000))
                        rec["settled"] = _wait_dom_stable(page, settle_ms=settle_ms, timeout_ms=timeout_ms)
                    elif act == "wait_for":
                        timeout_ms = int(step.get("timeout_ms", 5000))
                        _locate(page, as_text(step["selector"])).first.wait_for(timeout=timeout_ms)
                        rec["selector"] = as_text(step["selector"])
                    elif act == "reload":
                        resp = page.reload(wait_until="domcontentloaded")
                        rec["status"] = resp.status if resp else None
                    elif act == "screenshot":
                        raw_name = as_text(step.get("name")) or f"step_{idx}"
                        name = re.sub(r"[^A-Za-z0-9_-]+", "-", raw_name).strip("-") or f"step_{idx}"
                        shot_rel = f"evidence/screenshots/{name}.png"
                        shot_abs = workspace / shot_rel
                        shot_abs.parent.mkdir(parents=True, exist_ok=True)
                        page.screenshot(path=str(shot_abs), full_page=bool(step.get("full_page")))
                        rec["screenshot"] = shot_rel
                    elif act == "route_mock":
                        pattern = as_text(step.get("url"))
                        if not pattern:
                            raise SystemExit(f"ERROR: exec route_mock #{idx} requires 'url'.")
                        abort = bool(step.get("abort"))
                        err_code = as_text(step.get("error_code")) or "failed"
                        status = int(step.get("status", 200))
                        body_raw = step.get("body", "")
                        is_json = isinstance(body_raw, (dict, list))
                        body_str = json.dumps(body_raw, ensure_ascii=False) if is_json else as_text(body_raw)
                        ctype = as_text(step.get("content_type")) or ("application/json" if is_json else "text/plain")

                        def _make_handler(_abort=abort, _err=err_code, _st=status, _bd=body_str, _ct=ctype):
                            def _handler(route):
                                if _abort:
                                    route.abort(error_code=_err)
                                else:
                                    route.fulfill(status=_st, content_type=_ct, body=_bd)
                            return _handler

                        handler = _make_handler()
                        page.route(pattern, handler)
                        mocked_routes.append((pattern, handler))
                        rec["url"] = pattern
                        rec["status"] = "abort" if abort else status
                    elif act == "clear_routes":
                        for pat, handler in reversed(mocked_routes):
                            try:
                                page.unroute(pat, handler)
                            except Exception:
                                pass
                        mocked_routes.clear()
                    elif act == "offline":
                        enabled = bool(step.get("enabled", True))
                        ctx.set_offline(enabled)
                        offline_active = enabled
                        rec["enabled"] = enabled
                    elif act == "assert_text":
                        loc = _locate(page, as_text(step["selector"]))
                        actual_txt = redact_text((loc.first if step.get("first") else loc).inner_text())
                        rec["actual"] = actual_txt
                        if "equals" in step and actual_txt != as_text(step["equals"]):
                            raise AssertionError(f"Expected text == '{step['equals']}', got '{actual_txt}'")
                        if "contains" in step and as_text(step["contains"]) not in actual_txt:
                            raise AssertionError(f"Expected text containing '{step['contains']}', got '{actual_txt}'")
                    elif act == "assert_visible":
                        vis = _locate(page, as_text(step["selector"])).first.is_visible()
                        rec["visible"] = vis
                        if not vis:
                            raise AssertionError(f"Locator '{step['selector']}' is not visible")
                    elif act == "assert_url":
                        cur = redact_text(page.url)
                        rec["url"] = cur
                        if "contains" in step and as_text(step["contains"]) not in cur:
                            raise AssertionError(f"Expected URL containing '{step['contains']}', got '{cur}'")
                    elif act == "assert_clean":
                        snap = _drain_and_audit(page)
                        tel = snap.get("telemetry") or {}
                        allow_statuses = {int(s) for s in step.get("allow_statuses") or []}
                        net_errs = [n for n in tel.get("networkFailures") or [] if n.get("status") not in allow_statuses]
                        found = []
                        for key in ("consoleErrors", "pageErrors", "unhandledRejections", "graphqlErrors"):
                            if tel.get(key):
                                found.append(f"{key}={len(tel[key])}")
                        if net_errs:
                            found.append(f"networkFailures={len(net_errs)}")
                        rec["audit"] = snap
                        if found:
                            raise AssertionError("Runtime errors detected: " + ", ".join(found))
                    elif act == "audit":
                        rec["audit"] = _drain_and_audit(page)
                    else:
                        raise SystemExit(f"ERROR: Unsupported exec action '{act}' at step #{idx}.")
                except SystemExit:
                    raise
                except Exception as exc:
                    rec["ok"] = False
                    rec["error"] = redact_text(str(exc))
                    ok = False
                    failed_reason = f"step #{idx} ({act}): {rec['error']}"
                    step_logs.append(rec)
                    break
                step_logs.append(rec)

            probes = _drain_and_audit(page)
        finally:
            for pat, handler in reversed(mocked_routes):
                try:
                    page.unroute(pat, handler)
                except Exception:
                    pass
            if offline_active:
                try:
                    ctx.set_offline(False)
                except Exception:
                    pass
        out = {
            "ok": ok,
            "command": "exec",
            "final_url": redact_text(page.url),
            "steps": step_logs,
            **({"error": failed_reason} if failed_reason else {}),
            **probes,
        }
        _save_probe_artifacts(workspace, page, out_prefix, out, shot_suffix="_final")
        return out


_A11Y_FOCUS_JS = """() => {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) {
    return { active: false, tag: el ? el.tagName.toLowerCase() : 'none' };
  }
  const rect = el.getBoundingClientRect();
  const cs = getComputedStyle(el);
  const label = (el.innerText || el.getAttribute('aria-label') || el.name || el.id || el.tagName).trim().slice(0, 60);
  const ow = parseFloat(cs.outlineWidth || '0') || 0;
  const hasOutline = cs.outlineStyle && cs.outlineStyle !== 'none' && ow > 0;
  const hasBoxShadow = cs.boxShadow && cs.boxShadow !== 'none';
  let obscuredBy = null;
  if (rect.width > 0 && rect.height > 0 && rect.top >= 0 && rect.bottom <= window.innerHeight && rect.left >= 0 && rect.right <= window.innerWidth) {
    const hit = document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2);
    if (hit && hit !== el && !el.contains(hit) && !hit.contains(el)) {
      obscuredBy = (hit.id || hit.className || hit.tagName).toString().slice(0, 60);
    }
  }
  return {
    active: true,
    tag: el.tagName.toLowerCase(),
    id: el.id || '',
    type: el.getAttribute('type') || '',
    label,
    hasFocusIndicator: Boolean(hasOutline || hasBoxShadow),
    outline: `${cs.outlineStyle} ${cs.outlineWidth}`,
    boxShadow: cs.boxShadow !== 'none',
    obscuredBy,
    inViewport: rect.top >= 0 && rect.bottom <= window.innerHeight && rect.left >= 0 && rect.right <= window.innerWidth,
  };
}"""


def cmd_a11y_keyboard(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    vp = _parse_viewport(args.viewport)
    with _probe_session(workspace, meta, args, p, target_urls=[args.url], viewport=vp) as (_origins, _ctx, page):
        page.goto(args.url, wait_until="domcontentloaded")
        page.wait_for_timeout(args.settle_ms)

        stops: list[dict[str, Any]] = []
        missing_indicator: list[dict[str, Any]] = []
        obscured: list[dict[str, Any]] = []
        seen_keys: list[str] = []

        for step_idx in range(1, args.tabs + 1):
            page.keyboard.press("Tab")
            info = page.evaluate(_A11Y_FOCUS_JS)
            info["tab_step"] = step_idx
            stops.append(info)
            if info.get("active"):
                key = f"{info.get('tag')}|{info.get('id')}|{info.get('label')}"
                seen_keys.append(key)
                if not info.get("hasFocusIndicator"):
                    missing_indicator.append({"tab_step": step_idx, "tag": info.get("tag"), "label": info.get("label")})
                if info.get("obscuredBy"):
                    obscured.append({"tab_step": step_idx, "label": info.get("label"), "coveredBy": info.get("obscuredBy")})

        escape_result: dict[str, Any] | None = None
        if args.dialog_trigger:
            _locate(page, args.dialog_trigger).first.click()
            page.wait_for_timeout(150)
            before_esc = page.evaluate("document.querySelectorAll('[role=\"dialog\"], dialog[open]').length")
            page.keyboard.press("Escape")
            page.wait_for_timeout(150)
            after_esc = page.evaluate("document.querySelectorAll('[role=\"dialog\"], dialog[open]').length")
            escape_result = {
                "trigger": args.dialog_trigger,
                "open_dialogs_before_escape": before_esc,
                "open_dialogs_after_escape": after_esc,
                "closed_on_escape": after_esc < before_esc,
            }

        trapped = len(seen_keys) >= 6 and len(set(seen_keys[-6:])) <= 1
        probes = _drain_and_audit(page)
        out: dict[str, Any] = {
            "ok": True,
            "command": "a11y-keyboard",
            "url": redact_text(page.url),
            "viewport": args.viewport,
            "tabs_pressed": args.tabs,
            "unique_focus_targets": len(set(seen_keys)),
            "suspected_focus_trap": trapped,
            "missing_focus_indicator": missing_indicator,
            "obscured_on_focus": obscured,
            "stops": stops,
            **({"escape_check": escape_result} if escape_result is not None else {}),
            **probes,
        }
        _save_probe_artifacts(workspace, page, args.out_prefix, out)
        return out


_DISCOVER_JS = """() => {
  const seenRoots = new Set();
  const elements = [];
  function walk(root, depth) {
    if (!root || seenRoots.has(root) || depth > 4) return;
    seenRoots.add(root);
    const list = root.querySelectorAll ? root.querySelectorAll('*') : [];
    for (const el of list) {
      elements.push(el);
      if (el.shadowRoot) walk(el.shadowRoot, depth + 1);
    }
  }
  walk(document, 0);

  const labelFor = (el) => {
    const lbl = (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.innerText || el.value || '').trim().replace(/\\s+/g, ' ');
    return lbl.slice(0, 80);
  };
  const suggestLocator = (el) => {
    const tid = el.getAttribute('data-testid') || el.getAttribute('data-test');
    if (tid) return `testid=${tid}`;
    const aria = el.getAttribute('aria-label');
    if (aria) return `label=${aria.slice(0, 60)}`;
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || (tag === 'button' ? 'button' : (tag === 'a' ? 'link' : ''));
    const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 50);
    if (role && txt) return `role=${role}[name="${txt.replace(/"/g, '')}"]`;
    const ph = el.getAttribute('placeholder');
    if (ph) return `placeholder=${ph.slice(0, 60)}`;
    if (el.id) return `#${el.id}`;
    const name = el.getAttribute('name');
    if (name) return `${tag}[name="${name}"]`;
    return tag;
  };

  const links = [];
  const seenHref = new Set();
  const controls = [];
  const seenCtrl = new Set();
  let shadowHosts = 0;

  for (const el of elements) {
    if (el.shadowRoot) shadowHosts += 1;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a' && el.hasAttribute('href')) {
      const href = el.getAttribute('href') || '';
      if (href && !seenHref.has(href) && links.length < 80) {
        seenHref.add(href);
        links.push({ href, text: labelFor(el) });
      }
    }
    const isInteractive =
      tag === 'button' ||
      tag === 'input' ||
      tag === 'select' ||
      tag === 'textarea' ||
      el.getAttribute('role') === 'tab' ||
      el.getAttribute('role') === 'button';
    if (isInteractive && controls.length < 80) {
      const loc = suggestLocator(el);
      const key = `${tag}|${loc}`;
      if (!seenCtrl.has(key)) {
        seenCtrl.add(key);
        controls.push({
          tag,
          type: el.getAttribute('type') || el.getAttribute('role') || tag,
          label: labelFor(el) || el.getAttribute('name') || el.id || loc,
          locator: loc,
        });
      }
    }
  }
  return {
    title: (document.title || '').slice(0, 120),
    shadowHosts,
    links,
    controls,
  };
}"""


def _normalize_crawl_url(base_url: str, href: str, allowed_origins: set[str]) -> str | None:
    raw = (href or "").strip()
    if not raw or raw.startswith(("mailto:", "tel:", "javascript:", "data:")):
        return None
    full = urljoin(base_url, raw)
    parsed = urlparse(full)
    if parsed.scheme not in ("http", "https"):
        return None
    origin = f"{parsed.scheme}://{parsed.netloc}".lower()
    if allowed_origins and origin not in allowed_origins:
        return None
    lower_path = parsed.path.lower()
    if any(tok in lower_path for tok in ("/logout", "/signout", "/sign-out", "/log-out")):
        return None
    if parsed.fragment and not parsed.fragment.startswith("/"):
        return parsed._replace(fragment="").geturl()
    return parsed.geturl()


def _crawl_routes(page, start_url: str, origins: list[str], *, max_pages: int, wait_ms: int) -> list[dict[str, Any]]:
    start_parsed = urlparse(start_url)
    start_origin = f"{start_parsed.scheme}://{start_parsed.netloc}".lower()
    allowed = {f"{urlparse(o).scheme}://{urlparse(o).netloc}".lower() for o in origins if o} or {start_origin}

    queue: deque[str] = deque([start_url])
    visited: set[str] = set()
    pages_out: list[dict[str, Any]] = []

    while queue and len(visited) < max_pages:
        target = queue.popleft()
        if target in visited:
            continue
        visited.add(target)
        resp = page.goto(target, wait_until="domcontentloaded")
        page.wait_for_timeout(wait_ms)
        info = page.evaluate(_DISCOVER_JS)
        probes = _drain_and_audit(page)
        final_url = redact_text(page.url)
        pages_out.append(
            {
                "url": final_url,
                "status": resp.status if resp else None,
                "title": redact_text(as_text(info.get("title"))),
                "shadow_hosts": int(info.get("shadowHosts") or 0),
                "controls": info.get("controls") or [],
                "links_found": len(info.get("links") or []),
                **probes,
            }
        )
        for item in info.get("links") or []:
            nxt = _normalize_crawl_url(page.url, as_text(item.get("href")), allowed)
            if nxt and nxt not in visited and len(visited) + len(queue) < max_pages * 3:
                queue.append(nxt)
    return pages_out


def cmd_discover(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    vp = _parse_viewport(args.viewport)
    with _probe_session(workspace, meta, args, p, target_urls=[args.url], viewport=vp) as (origins, _ctx, page):
        pages = _crawl_routes(page, args.url, origins, max_pages=args.max_pages, wait_ms=args.wait_ms)
        atlas_controls: list[dict[str, Any]] = []
        seen_names: set[str] = set()
        for pg in pages:
            route_path = urlparse(pg["url"]).path or "/"
            for ctrl in pg.get("controls") or []:
                lbl = as_text(ctrl.get("label")) or as_text(ctrl.get("locator"))
                key = f"{route_path}|{lbl}"
                if key in seen_names:
                    continue
                seen_names.add(key)
                atlas_controls.append(
                    {
                        "page_or_route": route_path,
                        "control_name": lbl[:80],
                        "control_type": as_text(ctrl.get("type")) or as_text(ctrl.get("tag")),
                        "locator": as_text(ctrl.get("locator")),
                        "coverage_mode": "Deep" if len(atlas_controls) < 12 else "Sweep",
                        "tested_by": [],
                        "notes": "Auto-discovered by pw_probe discover (verify business intent & add oracle expectations).",
                    }
                )

        if args.emit_atlas:
            atlas_path = Path(args.emit_atlas).expanduser().resolve()
            write_json_atomic(atlas_path, {"controls": atlas_controls})

        out = {
            "ok": True,
            "command": "discover",
            "start_url": redact_text(args.url),
            "viewport": args.viewport,
            "routes_visited": [pg["url"] for pg in pages],
            "controls_discovered": len(atlas_controls),
            **({"atlas_path": str(Path(args.emit_atlas).expanduser().resolve())} if args.emit_atlas else {}),
            "pages": pages,
        }
        if args.out_prefix:
            out["evidence_json"] = _save_evidence_json(workspace, f"evidence/network/{args.out_prefix}.json", out)
        return out


def cmd_conflict_check(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    _require_staging(meta, "conflict-check")
    vp = _parse_viewport(args.viewport)
    with _probe_session(workspace, meta, args, p, target_urls=[args.url], viewport=vp) as (_origins, ctx, page_a):
        page_a.goto(args.url, wait_until="domcontentloaded")
        page_a.wait_for_timeout(args.settle_ms)

        page_b = ctx.new_page()
        page_b.add_init_script(path=str(PROBE_JS_PATH))
        try:
            page_b.goto(args.url, wait_until="domcontentloaded")
            page_b.wait_for_timeout(args.settle_ms)

            initial_text = (
                redact_text(_locate(page_a, args.watch_selector).first.inner_text())
                if args.watch_selector
                else ""
            )

            for pair in args.fill_a or []:
                sel, val = _parse_fill(pair)
                _locate(page_a, sel).first.fill(val)
            for pair in args.fill_b or []:
                sel, val = _parse_fill(pair)
                _locate(page_b, sel).first.fill(val)

            b_responses: list[dict[str, Any]] = []
            page_b.on(
                "response",
                lambda r: b_responses.append({"url": redact_text(r.url), "status": r.status, "method": r.request.method})
                if r.request.method != "GET" or r.status >= 400
                else None,
            )

            _locate(page_a, args.submit_selector).first.click()
            page_a.wait_for_timeout(args.settle_ms)
            _locate(page_b, args.submit_selector).first.click()
            page_b.wait_for_timeout(args.settle_ms)

            b_after_submit = (
                redact_text(_locate(page_b, args.watch_selector).first.inner_text())
                if args.watch_selector
                else ""
            )
            page_b.reload(wait_until="domcontentloaded")
            page_b.wait_for_timeout(args.settle_ms)
            b_after_reload = (
                redact_text(_locate(page_b, args.watch_selector).first.inner_text())
                if args.watch_selector
                else ""
            )
            probes = _drain_and_audit(page_b)
        finally:
            page_b.close()

        conflict_rejected = any(r.get("status") in (409, 412) for r in b_responses)
        out = {
            "ok": True,
            "command": "conflict-check",
            "url": redact_text(args.url),
            "initial_text": initial_text,
            "page_b_responses": b_responses,
            "conflict_rejected": conflict_rejected,
            "stale_overwrite_suspected": not conflict_rejected,
            "page_b_after_submit": b_after_submit,
            "page_b_after_reload": b_after_reload,
            **probes,
        }
        if args.out_prefix:
            out["evidence_json"] = _save_evidence_json(workspace, f"evidence/network/{args.out_prefix}.json", out)
        return out


def cmd_link_audit(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    with _probe_session(workspace, meta, args, p, target_urls=[args.url]) as (origins, ctx, page):
        page.goto(args.url, wait_until="domcontentloaded")
        page.wait_for_timeout(args.wait_ms)
        info = page.evaluate(_DISCOVER_JS)
        start_parsed = urlparse(page.url)
        allowed = {f"{urlparse(o).scheme}://{urlparse(o).netloc}".lower() for o in origins if o} or {
            f"{start_parsed.scheme}://{start_parsed.netloc}".lower()
        }

        candidates: list[str] = []
        seen: set[str] = set()
        for item in info.get("links") or []:
            nxt = _normalize_crawl_url(page.url, as_text(item.get("href")), allowed)
            if nxt and nxt not in seen:
                seen.add(nxt)
                candidates.append(nxt)
                if len(candidates) >= args.max_links:
                    break

        results: list[dict[str, Any]] = []
        broken: list[dict[str, Any]] = []
        for link_url in candidates:
            try:
                resp = ctx.request.get(link_url, timeout=10000)
                rec = {"url": redact_text(link_url), "status": resp.status, "ok": resp.status < 400}
            except Exception as exc:
                rec = {"url": redact_text(link_url), "status": None, "ok": False, "error": redact_text(str(exc))}
            results.append(rec)
            if not rec["ok"]:
                broken.append(rec)

        out = {
            "ok": True,
            "command": "link-audit",
            "url": redact_text(page.url),
            "checked_count": len(results),
            "broken_count": len(broken),
            "broken_links": broken,
            "links": results,
        }
        if args.out_prefix:
            out["evidence_json"] = _save_evidence_json(workspace, f"evidence/network/{args.out_prefix}.json", out)
        return out


def _collect_ci_findings(
    pages: list[dict[str, Any]],
    mobile_pages: list[dict[str, Any]],
    broken_links: list[dict[str, Any]],
    keyboard_res: dict[str, Any],
) -> list[dict[str, str]]:
    findings: list[dict[str, str]] = []
    seen_keys: set[str] = set()

    def _add(key: str, title: str, severity: str, category: str, defect_type: str, route: str, actual: str, expected: str) -> None:
        if key in seen_keys:
            return
        seen_keys.add(key)
        findings.append(
            {
                "title": title,
                "severity": severity,
                "category": category,
                "defect_type": defect_type,
                "path": route,
                "actual": actual,
                "expected": expected,
            }
        )

    for label, plist in (("desktop", pages), ("mobile", mobile_pages)):
        for pg in plist:
            route = urlparse(as_text(pg.get("url"))).path or "/"
            tel = pg.get("telemetry") or {}
            aud = pg.get("audit") or {}
            if tel.get("pageErrors"):
                _add(
                    f"pageerr|{route}",
                    f"Uncaught page error on {route}",
                    "High",
                    "Resilience & Concurrency",
                    "Functional",
                    route,
                    f"pageErrors={tel['pageErrors'][:2]}",
                    "Zero uncaught runtime page errors",
                )
            if tel.get("consoleErrors"):
                _add(
                    f"console|{route}",
                    f"Console errors emitted on {route}",
                    "Medium",
                    "Resilience & Concurrency",
                    "Functional",
                    route,
                    f"consoleErrors={tel['consoleErrors'][:2]}",
                    "Zero console.error messages during route load",
                )
            if tel.get("graphqlErrors"):
                _add(
                    f"gql|{route}",
                    f"HTTP 200 GraphQL error response on {route}",
                    "High",
                    "Resilience & Concurrency",
                    "Integration",
                    route,
                    f"graphqlErrors={tel['graphqlErrors'][:2]}",
                    "Surface GraphQL failures cleanly without silent errors",
                )
            http5xx = [n for n in tel.get("networkFailures") or [] if int(n.get("status") or 0) >= 500]
            if http5xx:
                _add(
                    f"5xx|{route}",
                    f"Server 5xx response on {route}",
                    "High",
                    "Resilience & Concurrency",
                    "Integration",
                    route,
                    f"networkFailures={http5xx[:2]}",
                    "Zero 5xx HTTP responses during navigation",
                )
            if aud.get("overflowX"):
                _add(
                    f"overflow|{label}|{route}",
                    f"Horizontal viewport overflow on {route} ({label})",
                    "Medium",
                    "UI & Content",
                    "UI/UX",
                    route,
                    f"scrollWidth exceeds innerWidth on {label} ({aud.get('overflowX')})",
                    "Zero horizontal page overflow across desktop and mobile viewports",
                )
            if aud.get("brokenImages"):
                _add(
                    f"img|{route}",
                    f"Broken image(s) on {route}",
                    "Medium",
                    "UI & Content",
                    "UI/UX",
                    route,
                    f"brokenImages={aud['brokenImages'][:3]}",
                    "All visible images load with naturalWidth > 0",
                )
            if aud.get("clientSecretExposure"):
                _add(
                    f"secret|{route}",
                    f"Potential secret token in client storage on {route}",
                    "High",
                    "Security & Privacy",
                    "Permission/Security",
                    route,
                    f"clientSecretExposure={aud['clientSecretExposure'][:2]}",
                    "Do not store secrets or JWT/API credentials in readable client storage",
                )
            if aud.get("unassociatedErrors"):
                _add(
                    f"ariaerr|{route}",
                    f"Invalid fields missing accessible error description on {route}",
                    "Low",
                    "Accessibility & Locale",
                    "Accessibility",
                    route,
                    f"unassociatedErrors={aud['unassociatedErrors'][:2]}",
                    "aria-invalid inputs reference an error element via aria-describedby",
                )

    for brk in broken_links:
        _add(
            f"link|{brk.get('url')}",
            f"Broken internal link ({brk.get('status') or 'error'}): {brk.get('url')}",
            "Medium",
            "UI & Content",
            "Functional",
            urlparse(as_text(brk.get("url"))).path or "/",
            f"GET {brk.get('url')} returned {brk.get('status') or brk.get('error')}",
            "All same-origin navigation links resolve cleanly (< 400)",
        )

    if keyboard_res.get("suspected_focus_trap"):
        route = urlparse(as_text(keyboard_res.get("url"))).path or "/"
        _add(
            f"focustrap|{route}",
            f"Suspected keyboard focus trap on {route}",
            "High",
            "Accessibility & Locale",
            "Accessibility",
            route,
            "Repeated Tab navigation stalled on a single element",
            "Keyboard focus advances cleanly through interactive elements",
        )
    return findings


def cmd_ci_audit(workspace: Path, meta: dict, args: argparse.Namespace, p) -> dict:
    import qa_record
    import qa_export
    from qa_common import load_workspace, now_iso, slugify as _slugify

    with _probe_session(
        workspace, meta, args, p, target_urls=[args.url], viewport={"width": 1440, "height": 900}
    ) as (origins, ctx, page):
        desktop_pages = _crawl_routes(page, args.url, origins, max_pages=args.max_pages, wait_ms=args.wait_ms)

        # Capture keyboard audit on entry URL
        page.goto(args.url, wait_until="domcontentloaded")
        page.wait_for_timeout(args.wait_ms)
        stops = []
        seen_keys = []
        for idx in range(1, 16):
            page.keyboard.press("Tab")
            info = page.evaluate(_A11Y_FOCUS_JS)
            stops.append(info)
            if info.get("active"):
                seen_keys.append(f"{info.get('tag')}|{info.get('id')}|{info.get('label')}")
        keyboard_res = {
            "url": redact_text(page.url),
            "suspected_focus_trap": len(seen_keys) >= 6 and len(set(seen_keys[-6:])) <= 1,
        }

        # Link audit on entry URL
        page.goto(args.url, wait_until="domcontentloaded")
        page.wait_for_timeout(args.wait_ms)
        info = page.evaluate(_DISCOVER_JS)
        allowed = {f"{urlparse(o).scheme}://{urlparse(o).netloc}".lower() for o in origins if o} or {
            f"{urlparse(page.url).scheme}://{urlparse(page.url).netloc}".lower()
        }
        broken_links: list[dict[str, Any]] = []
        seen_links: set[str] = set()
        for item in info.get("links") or []:
            nxt = _normalize_crawl_url(page.url, as_text(item.get("href")), allowed)
            if nxt and nxt not in seen_links and len(seen_links) < args.max_links:
                seen_links.add(nxt)
                try:
                    resp = ctx.request.get(nxt, timeout=10000)
                    if resp.status >= 400:
                        broken_links.append({"url": redact_text(nxt), "status": resp.status})
                except Exception as exc:
                    broken_links.append({"url": redact_text(nxt), "status": None, "error": redact_text(str(exc))})

        mobile_pages: list[dict[str, Any]] = []
        if not args.no_mobile:
            page.set_viewport_size({"width": 390, "height": 844})
            for pg in desktop_pages:
                resp = page.goto(pg["url"], wait_until="domcontentloaded")
                page.wait_for_timeout(args.wait_ms)
                mobile_pages.append({"url": redact_text(page.url), "status": resp.status if resp else None, **_drain_and_audit(page)})

    findings = _collect_ci_findings(desktop_pages, mobile_pages, broken_links, keyboard_res)

    controls_payload = []
    test_cases_payload = []
    for pg in desktop_pages[:10]:
        rpath = urlparse(pg["url"]).path or "/"
        controls_payload.append(
            {
                "module": rpath.strip("/").split("/")[0] or "home",
                "path": rpath,
                "label": f"route:{rpath}",
                "control": "link",
                "tested_by": [],
            }
        )

    summary_rel = "evidence/network/ci_audit_summary.json"
    _save_evidence_json(
        workspace,
        summary_rel,
        {
            "routes_crawled": len(desktop_pages),
            "links_checked": len(seen_links),
            "broken_links": broken_links,
            "keyboard": keyboard_res,
            "findings": findings,
        },
    )

    for idx, f in enumerate(findings, 1):
        test_cases_payload.append(
            {
                "id": f"CI-{idx:04d}",
                "module": (f["path"] or "/").strip("/").split("/")[0] or "home",
                "path": f["path"] or "/",
                "title": f["title"],
                "category": f["category"],
                "technique": "Automated CI Audit",
                "priority": "P1" if f["severity"] in ("High", "Critical") else "P2",
                "role": "default",
                "reason": f"Automated CI check verifying {f['path'] or '/'} runtime, layout, link, and accessibility health.",
                "steps": [f"Navigate to {f['path'] or '/'} and run automated CI telemetry & DOM probes."],
                "status": "Fail",
                "severity": f["severity"],
                "defect_type": f["defect_type"],
                "oracle": {
                    "type": "Deterministic Probe",
                    "source": "pw_probe ci-audit",
                    "confidence": "High",
                },
                "expected": f["expected"],
                "actual": f["actual"],
                "triage": {
                    "disposition": "Defect",
                    "reason": f"Confirmed by automated CI probe on {f['path'] or '/'}: {f['title']}.",
                },
                "evidence": [summary_rel],
                "suggestion": f"Investigate and resolve: {f['title']} ({f['expected']}).",
                "executed_at": now_iso(),
            }
        )

    if not test_cases_payload:
        entry_path = urlparse(args.url).path or "/"
        test_cases_payload.append(
            {
                "id": "CI-0001",
                "module": entry_path.strip("/").split("/")[0] or "home",
                "path": entry_path,
                "title": "Automated CI health sweep passes across discovered routes",
                "category": "UI & Content",
                "technique": "Automated CI Audit",
                "priority": "P1",
                "role": "default",
                "reason": "Baseline automated CI health sweep across discovered routes.",
                "steps": [f"Crawl up to {args.max_pages} routes starting at {entry_path}."],
                "status": "Pass",
                "severity": "None",
                "oracle": {
                    "type": "Deterministic Probe",
                    "source": "pw_probe ci-audit",
                    "confidence": "High",
                },
                "expected": "Zero console/page/5xx/overflow/broken-link/focus-trap findings",
                "actual": f"Crawled {len(desktop_pages)} routes cleanly",
                "evidence": [summary_rel],
                "executed_at": now_iso(),
            }
        )

    bundle = {
        "controls": controls_payload,
        "test_cases": test_cases_payload,
        "auto_seed_defects": True,
    }
    bundle_path = workspace / "evidence/network/ci_audit_bundle.json"
    write_json_atomic(bundle_path, bundle)
    qa_record.cmd_ingest(workspace, argparse.Namespace(stdin=False, file=str(bundle_path)))

    loaded = load_workspace(workspace)
    if args.sarif:
        qa_export.export_sarif(loaded, Path(args.sarif).expanduser().resolve())
    if args.playwright_tests:
        qa_export.export_playwright_tests(loaded, workspace / "exported-tests", fmt=args.playwright_tests)

    report_written = None
    try:
        import subprocess
        report_out = workspace / f"CI_Report_{_slugify(as_text(meta.get('app')), 'app')}.xlsx"
        subprocess.run(
            [sys.executable, str(Path(__file__).with_name("build_report.py")), str(workspace), "--allow-incomplete", "--force", "--output", str(report_out)],
            check=False,
            capture_output=True,
            text=True,
        )
        if report_out.exists():
            report_written = str(report_out)
    except Exception:
        pass

    fail_mode = args.fail_on
    sevs = [f["severity"] for f in findings]
    should_fail = (
        (fail_mode == "any" and bool(findings))
        or (fail_mode == "high" and any(s in ("High", "Critical") for s in sevs))
        or (fail_mode == "critical" and "Critical" in sevs)
    )
    return {
        "ok": not should_fail,
        "command": "ci-audit",
        "routes_crawled": len(desktop_pages),
        "links_checked": len(seen_links),
        "broken_links": len(broken_links),
        "defects_found": len(findings),
        "findings": findings,
        **({"report": report_written} if report_written else {}),
        **({"sarif": str(Path(args.sarif).expanduser().resolve())} if args.sarif else {}),
    }


def _add_login_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--login-url", default="")
    p.add_argument("--user", default="")
    p.add_argument("--password", default="")
    p.add_argument("--user-sel", default='input[name="username"], input[name="email"], input[type="email"]')
    p.add_argument("--pass-sel", default='input[name="password"], input[type="password"]')
    p.add_argument("--submit-sel", default='button[type="submit"], input[type="submit"]')
    p.add_argument("--storage-state", default="", help="Path to Playwright storage_state JSON outside workspace")
    p.add_argument("--headed", action="store_true", help="Run browser in headed mode")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic Playwright probe runner for blackbox-ui-qa.")
    parser.add_argument("workspace", help="Workspace directory")
    sub = parser.add_subparsers(dest="command", required=True)

    p_sw = sub.add_parser("sweep", help="Sweep routes across viewports and save screenshots + probe telemetry")
    _add_login_flags(p_sw)
    p_sw.add_argument("--url", action="append", required=True)
    p_sw.add_argument("--viewport", action="append", default=[])
    p_sw.add_argument("--wait-ms", type=int, default=350)

    p_rs = sub.add_parser("race-search", help="Fire back-to-back search inputs to detect async race conditions")
    _add_login_flags(p_rs)
    p_rs.add_argument("--url", required=True)
    p_rs.add_argument("--selector", required=True)
    p_rs.add_argument("--query-a", required=True)
    p_rs.add_argument("--query-b", required=True)
    p_rs.add_argument("--delay-ms", type=int, default=30)
    p_rs.add_argument("--settle-ms", type=int, default=600)
    p_rs.add_argument("--result-selector", default="")
    p_rs.add_argument("--out-prefix", default="")

    p_ds = sub.add_parser("double-submit", help="Trigger rapid double-click submit to test idempotency")
    _add_login_flags(p_ds)
    p_ds.add_argument("--url", required=True)
    p_ds.add_argument("--fill", action="append", help="selector=value")
    p_ds.add_argument("--submit-selector", required=True)
    p_ds.add_argument("--count-selector", default="")
    p_ds.add_argument("--settle-ms", type=int, default=500)
    p_ds.add_argument("--out-prefix", default="")

    p_rc = sub.add_parser("reload-check", help="Submit an action, hard-reload, and verify persistence")
    _add_login_flags(p_rc)
    p_rc.add_argument("--url", required=True)
    p_rc.add_argument("--fill", action="append", help="selector=value")
    p_rc.add_argument("--submit-selector", required=True)
    p_rc.add_argument("--watch-selector", required=True)
    p_rc.add_argument("--settle-ms", type=int, default=350)
    p_rc.add_argument("--out-prefix", default="")

    p_az = sub.add_parser("authz-url", help="Test direct URL access as a secondary role in an isolated context")
    _add_login_flags(p_az)
    p_az.add_argument("--role", default="viewer")
    p_az.add_argument("--target-url", required=True)
    p_az.add_argument("--settle-ms", type=int, default=300)
    p_az.add_argument("--out-prefix", default="")

    p_sa = sub.add_parser("save-auth", help="Log in cleanly and save Playwright storageState outside the workspace")
    _add_login_flags(p_sa)
    p_sa.add_argument("--url", default="", help="Alias for --login-url")
    p_sa.add_argument("--fill", action="append", help="selector=value")
    p_sa.add_argument("--click", action="append", help="selector to click")
    p_sa.add_argument("--wait-ms", type=int, default=400)
    p_sa.add_argument("--out", required=True, help="Output JSON path outside the QA workspace")

    p_ex = sub.add_parser("exec", help="Execute a declarative multi-step JSON browser sequence with assertions and probes")
    _add_login_flags(p_ex)
    p_ex.add_argument("--stdin", action="store_true", help="Read exec plan JSON from stdin")
    p_ex.add_argument("--file", default="", help="Read exec plan JSON from file")
    p_ex.add_argument("--out-prefix", default="")

    p_ak = sub.add_parser("a11y-keyboard", help="Run automated Tab/Shift/Escape keyboard traversal and WCAG 2.2 focus checks")
    _add_login_flags(p_ak)
    p_ak.add_argument("--url", required=True)
    p_ak.add_argument("--tabs", type=int, default=25)
    p_ak.add_argument("--viewport", default="1440x900")
    p_ak.add_argument("--dialog-trigger", default="", help="Optional selector to open a modal/dialog and verify Escape closes it")
    p_ak.add_argument("--settle-ms", type=int, default=300)
    p_ak.add_argument("--out-prefix", default="")

    p_dl = sub.add_parser("deeplink-check", help="Verify SPA query/hash state and view content survive hard reload")
    _add_login_flags(p_dl)
    p_dl.add_argument("--url", required=True)
    p_dl.add_argument("--click", default="", help="Optional selector to click before reload (e.g. a tab or filter)")
    p_dl.add_argument("--expected-url-part", default="", help="Substring expected in URL before and after reload")
    p_dl.add_argument("--watch-selector", default="body", help="Selector whose text should survive reload")
    p_dl.add_argument("--settle-ms", type=int, default=350)
    p_dl.add_argument("--out-prefix", default="")

    p_dc = sub.add_parser("discover", help="Read-only BFS route & Shadow DOM control discovery within authorized origins")
    _add_login_flags(p_dc)
    p_dc.add_argument("--url", required=True)
    p_dc.add_argument("--max-pages", type=int, default=12)
    p_dc.add_argument("--viewport", default="1440x900")
    p_dc.add_argument("--wait-ms", type=int, default=250)
    p_dc.add_argument("--emit-atlas", default="", help="Optional path to write discovered Field Atlas seed JSON")
    p_dc.add_argument("--out-prefix", default="")

    p_cc = sub.add_parser("conflict-check", help="Test two parallel edits in separate tabs for stale-write conflicts")
    _add_login_flags(p_cc)
    p_cc.add_argument("--url", required=True)
    p_cc.add_argument("--fill-a", action="append", required=True, help="selector=value on tab A")
    p_cc.add_argument("--fill-b", action="append", required=True, help="selector=value on tab B")
    p_cc.add_argument("--submit-selector", required=True)
    p_cc.add_argument("--watch-selector", default="")
    p_cc.add_argument("--viewport", default="1280x800")
    p_cc.add_argument("--settle-ms", type=int, default=350)
    p_cc.add_argument("--out-prefix", default="")

    p_la = sub.add_parser("link-audit", help="Check same-origin links on a page for 4xx/5xx responses")
    _add_login_flags(p_la)
    p_la.add_argument("--url", required=True)
    p_la.add_argument("--max-links", type=int, default=40)
    p_la.add_argument("--wait-ms", type=int, default=250)
    p_la.add_argument("--out-prefix", default="")

    p_ci = sub.add_parser("ci-audit", help="Automated zero-LLM read-only audit with SARIF and report generation")
    _add_login_flags(p_ci)
    p_ci.add_argument("--url", required=True)
    p_ci.add_argument("--max-pages", type=int, default=10)
    p_ci.add_argument("--max-links", type=int, default=30)
    p_ci.add_argument("--wait-ms", type=int, default=250)
    p_ci.add_argument("--no-mobile", action="store_true", help="Skip 390x844 mobile viewport pass")
    p_ci.add_argument("--sarif", default="", help="Optional SARIF 2.1.0 output path")
    p_ci.add_argument("--playwright-tests", choices=["ts", "py", "both"], default="", help="Optional exported regression tests")
    p_ci.add_argument("--fail-on", choices=["none", "any", "high", "critical"], default="any")

    return parser


def main() -> int:
    configure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args()
    workspace = Path(args.workspace).expanduser().resolve()
    if not workspace.is_dir():
        print(f"ERROR: Workspace not found: {workspace}", file=sys.stderr)
        return 1

    if args.command == "sweep" and not args.viewport:
        args.viewport = ["1440x900", "390x844"]

    meta = _load_meta(workspace)

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        print(
            "Playwright is optional and not installed. Install with: pip install playwright && playwright install chromium",
            file=sys.stderr,
        )
        print(f"Import error: {exc}", file=sys.stderr)
        return 2

    dispatch = {
        "sweep": cmd_sweep,
        "race-search": cmd_race_search,
        "double-submit": cmd_double_submit,
        "reload-check": cmd_reload_check,
        "authz-url": cmd_authz_url,
        "save-auth": cmd_save_auth,
        "exec": cmd_exec,
        "a11y-keyboard": cmd_a11y_keyboard,
        "deeplink-check": cmd_deeplink_check,
        "discover": cmd_discover,
        "conflict-check": cmd_conflict_check,
        "link-audit": cmd_link_audit,
        "ci-audit": cmd_ci_audit,
    }
    with sync_playwright() as p:
        result = dispatch[args.command](workspace, meta, args, p)

    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
