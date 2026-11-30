#!/usr/bin/env python3
"""Unified CLI entrypoint (`blackbox-qa`) wrapping all blackbox-ui-qa tools."""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from qa_common import configure_utf8_stdio  # noqa: E402

COMMANDS = {
    "init": SCRIPTS_DIR / "init_workspace.py",
    "record": SCRIPTS_DIR / "qa_record.py",
    "validate": SCRIPTS_DIR / "validate_workspace.py",
    "report": SCRIPTS_DIR / "build_report.py",
    "probe": SCRIPTS_DIR / "pw_probe.py",
    "diff": SCRIPTS_DIR / "qa_diff.py",
    "export": SCRIPTS_DIR / "qa_export.py",
}


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help", "help"):
        print("Usage: blackbox-qa <command> [args...]\n")
        print("Commands:")
        print("  init       Scaffold a new QA workspace (init_workspace.py)")
        print("  record     Atomically record/ingest workspace artifacts (qa_record.py)")
        print("  probe      Run deterministic Playwright probes & crawls (pw_probe.py)")
        print("  validate   Run strict schema, evidence & secret checks (validate_workspace.py)")
        print("  report     Build .xlsx, DEFECTS.md, REPORT.html, SARIF & tests (build_report.py)")
        print("  export     Export runnable Playwright tests & SARIF 2.1.0 (qa_export.py)")
        print("  diff       Compare baseline vs current QA workspace (qa_diff.py)")
        return 0

    cmd = args[0]
    target = COMMANDS.get(cmd)
    if target is None or not target.is_file():
        print(f"ERROR: Unknown command '{cmd}'. Run `blackbox-qa --help`.", file=sys.stderr)
        return 2

    old_argv = sys.argv
    sys.argv = [str(target), *args[1:]]
    try:
        runpy.run_path(str(target), run_name="__main__")
        return 0
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if code is None else 1)
    finally:
        sys.argv = old_argv


if __name__ == "__main__":
    raise SystemExit(main())
