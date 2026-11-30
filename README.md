# Blackbox UI QA

**Turn any coding agent into an adversarial, evidence-backed QA engineer for web apps you can only test through the UI.**

[![Version](https://img.shields.io/badge/version-3.0.0-blue)](CHANGELOG.md)
[![CI](https://github.com/AffanKhan007/blackbox-ui-qa/actions/workflows/validate.yml/badge.svg)](https://github.com/AffanKhan007/blackbox-ui-qa/actions/workflows/validate.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB)](requirements.txt)
[![Live Sample Report](https://img.shields.io/badge/Live_Demo-Sample_Report-2F5597)](https://affankhan007.github.io/blackbox-ui-qa/)

**[View Live Sample Report](https://affankhan007.github.io/blackbox-ui-qa/)** · **[Sample Deliverables](examples/README.md)** · **[Adversarial QA Gym](evals/gym/server.py)** · **[Changelog](CHANGELOG.md)**

When source code is unavailable, generic AI "QA" turns into shallow button-clicking that misses tax/rounding bugs, reload data loss, async search races, and direct-URL RBAC bypasses—or floods you with false alarms.

`blackbox-ui-qa` installs in one command and gives Claude Code, OpenCode, Codex, Cursor, Windsurf, Gemini, and Copilot an adversarial black-box methodology, SSE-safe + Shadow-DOM browser telemetry, deterministic Playwright probes with semantic locators, a strict secret-scan validator, and exportable CI tests + SARIF diagnostics alongside three ready-to-ship deliverables.

### One-Line Install & First Run

```bash
npx skills add AffanKhan007/blackbox-ui-qa
```

Then ask your agent:
> Use `blackbox-ui-qa` to audit our staging app at `https://staging.example.com` (staging confirmed). Logins: Admin (`admin@test.com`) and Viewer (`viewer@test.com`). Scope: Orders, Settings, Billing. Forbidden: send real emails or delete non-`QA_` records. Depth: Deep.

![Interactive HTML Report Preview](assets/report-preview.png)

---

## Verified Benchmark Scorecard (`evals/gym/`)

Measured against our self-contained, zero-dependency 11-bug + 2-trap [Adversarial QA Gym](evals/gym/server.py) and graded automatically with [`evals/score_gym_run.py`](evals/score_gym_run.py):

| Run Configuration | Scope | Planted-Bug Recall | False-Positive Traps | Validation & Secret Scan | Cleanup |
|---|---|---|---|---|---|
| **Restricted Webview** (`js_eval: false`) | 8-bug baseline | `7 / 8` (`87.5%`) | `0` violations | `0` errors | Restored & clean |
| **`pw_probe.py` + `browser_probes.js` + `ingest`** | 8-bug baseline | **`8 / 8` (`100.0%`)** in `24.13s` | **`0` violations** | **`0` errors** | Restored & clean |
| **Full SPA/AI Gym Suite (`v3.0.0`, [`run_gym_benchmark.py`](evals/run_gym_benchmark.py))** | **11 bugs** (incl. `409` rollback, `?tab=` deep-link, SSE citation, `discover` + `.spec.ts`/SARIF) | **`11 / 11` (`100.0%`)** in `51.45s` | **`0` violations** | **`0` errors** | Restored & clean |

Run the entire 11/11 benchmark yourself in one command (`pip install openpyxl playwright && playwright install chromium`):

```bash
python evals/run_gym_benchmark.py
```

---

## How `blackbox-ui-qa` Compares

| Capability | Ad-Hoc UI Prompting | Generic Browser MCP / CLI | Standard Playwright E2E Agents | `blackbox-ui-qa` (`v3.0.0`) |
|---|---|---|---|---|
| **External math / domain oracles (`calc/*.py`)** | No (trusts UI math) | No | Partial | **Yes (before observing UI)** |
| **Shadow DOM + GraphQL `200` + 1.5s toast sensor** | Misses transient UI | Manual only | Partial | **Automatic (`browser_probes.js`)** |
| **WCAG 2.2 AA contrast + focus + storage secret check** | No | No | Manual / plugins | **Built-in (`__QA_AUDIT__` + `a11y-keyboard`)** |
| **Millisecond races, `409` mocks, multi-tab conflicts** | Flaky / misses timing | Script manually | Script manually | **1-command probes (`pw_probe.py`)** |
| **6-way anomaly triage (zero invented bugs)** | High false positives | N/A | N/A | **Mandatory triage + `Needs Clarification`** |
| **Hard evidence, secret & config-restore gate** | None | None | Partial | **`--strict` gate + SARIF 2.1.0** |
| **CI regression export (`.spec.ts` / `.py`)** | No | No | Code-first only | **Compiles verified flows (`qa_export.py`)** |

---

## Why `blackbox-ui-qa` Beats Ad-Hoc UI Clicking

| Failure Mode of Ad-Hoc AI QA | How `blackbox-ui-qa` Solves It |
|---|---|
| **Trusts the app's own math** | **Oracle before actual:** Computes totals, proration, and rounding externally in `calc/*.py` before judging UI output. |
| **Trusts a green "Saved!" toast** | **7-surface persistence:** Verifies immediate UI, hard reload, sibling lists, downstream modules/reports, exports, audit logs, and network payloads. |
| **Misses 1.5s toasts & GraphQL HTTP 200 errors** | **`browser_probes.js` telemetry:** Attaches `MutationObserver`, SSE-safe `fetch`/XHR hooks, and WCAG 2.2 DOM audits with automatic secret redaction. |
| **Can't catch millisecond race conditions** | **`pw_probe.py` accelerator:** Triggers concurrent search races, double-submits, deep-link reloads, keyboard Tab audits, and isolated-role URL checks. |
| **Cries wolf on ambiguous UX** | **6-way anomaly triage:** Separates `Test artifact`, `Environment/data`, `Expected variant`, `Oracle gap`, and `Observation`—only oracle-backed bugs become `Fail`. |
| **Hand-written, unverified summaries** | **Hard validation gate:** Blocks un-evidenced `Pass`/`Fail`, `0`-byte files, unrestored settings, and leaked tokens/JWTs across `.html`/`.har`/`.json`/`.txt`. |

---

## Workflow & Deliverables

```mermaid
flowchart LR
    Intake["Intake & Safety Gate\n(meta.json, staging_confirmed)"] --> S1["Stage 1: Rapid Map & Sweep\n(browser_probes.js, 01-app-map.md)"]
    S1 --> S2["Stage 2: Model & Risk Execution\n(perturbations, calc/*.py, pw_probe.py)"]
    S2 --> Rec["Atomic Recording\n(qa_record.py ingest / CLI)"]
    Rec --> Val["Hard Validation Gate\n(validate_workspace.py + scan_secrets)"]
    Val --> Out["build_report.py"]
    Out --> Xlsx["QA_Report_*.xlsx\n(8 tabs + charts)"]
    Out --> Html["REPORT.html\n(self-contained + base64 shots)"]
    Out --> Md["DEFECTS.md\n(copy-paste tickets)"]
    Out --> CI["exported-tests/ + .sarif\n(Playwright CI & Code Scanning)"]
```

Every validated run generates three synchronized deliverables (or an interactive Excel runbook in `--guided-sheet` mode), plus optional CI artifacts via [`scripts/qa_export.py`](scripts/qa_export.py):

1. **[`REPORT.html`](https://affankhan007.github.io/blackbox-ui-qa/)** — Self-contained, XSS-escaped interactive HTML report with base64-inlined screenshots, KPI cards, and live filters.
2. **[`DEFECTS.md`](examples/DEFECTS.md)** — Severity-sorted (`Critical` → `Enhancement`), copy-pasteable GitHub/Jira/Linear tickets with linked test-case oracles.
3. **[`QA_Report_<app>.xlsx`](examples/demo_report.xlsx)** — Styled 8-sheet workbook (`Summary` with charts & reconciliation, `Test Cases`, `Defects`, `Coverage`, `Field Atlas`, `Relationships`, `Test Data & Config`, `Open Questions`).
4. **Runnable `.spec.ts` / `.py` Tests & `SARIF 2.1.0`** — Pass `--playwright-tests ts|py|both` and `--sarif results.sarif` to compile reproduced defects/traces into CI regression specs and GitHub Code Scanning / VS Code SARIF diagnostics.

Inspect tracked sample outputs in [`examples/`](examples/README.md). To render a local walkthrough video (`assets/demo.webm`, gitignored), run [`assets/record_demo.py`](assets/record_demo.py).

---

## Installation & Depth Modes

**Prerequisites:** Python `3.10+` with `openpyxl>=3.1` (`pip install -r requirements.txt` or `pip install -e ".[browser]"` for the unified `blackbox-qa` CLI), plus any browser driver (host browser tool, Playwright MCP, Chrome DevTools MCP, or optional `pip install playwright && playwright install chromium`), or Guided Mode without a browser.

| Method | Command |
|---|---|
| **Universal (`npx skills`)** | `npx skills add AffanKhan007/blackbox-ui-qa` |
| **Linux / macOS** | `git clone https://github.com/AffanKhan007/blackbox-ui-qa.git && cd blackbox-ui-qa && ./install.sh --global --host all` |
| **Windows PowerShell** | `.\install.ps1 -Scope Global -HostName all` |

Supported `--host` / `-HostName` targets: `universal`, `claude`, `opencode`, `codex`, `cursor`, `windsurf`, `gemini`, `copilot`, `all`.

### Depth Modes

| Depth | Rigor & Coverage |
|---|---|
| **`Quick`** | Navigation map, passive error/layout sweep, smoke + top P0 risks (`sampled` atlas). |
| **`Standard`** | Full navigation map, risk-targeted controls, interleaved P0/P1 flows, multi-role checks. |
| **`Deep`** *(default)* | `Standard` **plus** Ring 0/1 cross-module modeling, config perturbations (logged & restored), external `calc/*.py` math checks, 7-surface persistence, `configuration_matrix`, and 1 gap-hunt loop. |
| **`Exhaustive`** | `Deep` **plus** `full` atlas accounting (every control tested or explained), pairwise config interactions, and repeated gap-hunt loops until dry. |

---

## CLI Quick Reference

Core golden path (`scripts/` — pure stdlib except `build_report.py` needing `openpyxl` and optional `pw_probe.py` needing `playwright`; also callable via `python scripts/qa_cli.py` or `blackbox-qa` when installed):

```bash
python scripts/init_workspace.py --app "Acme HR" --url "https://staging.example.com" --module Payroll --depth deep
python scripts/pw_probe.py <ws> save-auth --login-url <url>/login --user admin --password "..." --out /tmp/qa_admin.json
python scripts/pw_probe.py <ws> discover --storage-state /tmp/qa_admin.json --url <url>/orders --emit-atlas atlas_seed.json
python scripts/pw_probe.py <ws> exec --storage-state /tmp/qa_admin.json --file steps.json
python scripts/qa_record.py <ws> ingest --file bundle.json
python scripts/validate_workspace.py <ws> --strict
python scripts/build_report.py <ws> --playwright-tests ts --sarif results.sarif
```

<details>
<summary>All Playwright probes, zero-LLM CI audit, guided round-trip, and diff commands</summary>

```bash
# Playwright probes (auto-injects scripts/browser_probes.js + supports role=/label=/placeholder=/text=/testid=/CSS locators)
python scripts/pw_probe.py <ws> discover --storage-state /tmp/qa_admin.json --url <url>/orders --max-pages 12
python scripts/pw_probe.py <ws> sweep --storage-state /tmp/qa_admin.json --url <url>/orders --url "<url>/orders?tab=confirmed"
python scripts/pw_probe.py <ws> deeplink-check --storage-state /tmp/qa_admin.json --url <url>/orders --click 'button[data-tab="confirmed"]' --expected-url-part tab=confirmed --watch-selector "#orders-tbody"
python scripts/pw_probe.py <ws> conflict-check --storage-state /tmp/qa_admin.json --url <url>/orders/edit?id=1 --fill-a 'input[name="customer"]=QA_A' --fill-b 'input[name="customer"]=QA_B' --submit-selector 'button[type="submit"]'
python scripts/pw_probe.py <ws> link-audit --storage-state /tmp/qa_admin.json --url <url>/orders
python scripts/pw_probe.py <ws> ci-audit --storage-state /tmp/qa_admin.json --url <url>/orders --sarif results.sarif --playwright-tests ts
python scripts/pw_probe.py <ws> a11y-keyboard --storage-state /tmp/qa_admin.json --url <url>/orders --tabs 25
python scripts/pw_probe.py <ws> race-search --url <url>/orders --selector "#order-search" --query-a alpha --query-b beta
python scripts/pw_probe.py <ws> double-submit --url <url>/orders --fill 'input[name="customer"]=QA_DBL' --submit-selector "#create-order-btn"
python scripts/pw_probe.py <ws> reload-check --url <url>/orders/detail?id=1 --fill "#note-input=QA_NOTE" --submit-selector '#note-form button[type="submit"]' --watch-selector "#note-display"
python scripts/pw_probe.py <ws> authz-url --login-url <url>/login --user viewer --password "..." --role viewer --target-url <url>/orders/edit?id=1

# Guided execution sheet round-trip, standalone export & cross-run diffing
python scripts/build_report.py <ws> --guided-sheet
python scripts/qa_record.py <ws> import-guided --file Guided_Execution_acme-hr.xlsx
python scripts/qa_export.py <ws> --playwright-tests both --sarif results.sarif
python scripts/qa_diff.py <baseline_ws> <current_ws>

# Reproducible 11/11 Adversarial Gym & test suite
python evals/run_gym_benchmark.py
python evals/gym/server.py --port 8765
python evals/score_gym_run.py <workspace> --json
python examples/make_demo.py
python tests/check_skill.py
python tests/smoke_test.py
```

</details>

### Repository Layout

```text
blackbox-ui-qa/
├── SKILL.md                             # Core skill instructions & 3-stage loop
├── references/                          # Progressive-disclosure playbooks (6 guides)
├── scripts/                             # Browser sensor, Playwright probes, atomic CLI, validator & builders
├── docs/index.html                      # Self-contained GitHub Pages live sample report
├── assets/                              # Social preview banner, report preview & demo capture script
├── examples/                            # Synthetic demo generator & sample deliverables
├── evals/                               # Eval prompts, offline Adversarial QA Gym & grader
├── tests/                               # Package integrity & end-to-end smoke suite
├── install.sh / install.ps1             # Cross-platform installers for 8 agent hosts
└── .github/workflows/validate.yml       # Ubuntu/Windows × Python 3.10–3.12 + Node JS check
```

## License

MIT — see [LICENSE](LICENSE).
