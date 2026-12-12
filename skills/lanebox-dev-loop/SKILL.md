---
name: lanebox-dev-loop
description: Coding Agent workflow for LaneBox side-car microservice testing. Use after finishing feature code changes on a branch to run Git/SQL preflight, deploy only changed services into an isolated swimlane, run ingress smoke probes, inspect log summaries, trigger @XxlJob handlers, and put idle containers to sleep.
---

# LaneBox Dev-Test Loop

Use either the **LaneBox MCP Server** (`lanebox-mcp`) or the zero-dependency CLI (`cli/lanectl.py --json`) to validate feature branches against an isolated side-car swimlane without touching shared test CI or Kubernetes baseline deployments.

## Recommended Agent Verification Workflow

1. **Preflight (`lane_plan` / `lanectl plan`)**
   - Check uncommitted changes, normalized DNS lane tag, and `sql_changes` (warn the user if database migrations changed relative to `main`).
2. **Inspect Lane Matrix (`lane_matrix` / `lanectl lanes --tag <tag>`)**
   - Confirm changed services hit the swimlane while untouched services automatically fall back to the shared baseline.
3. **End-to-End Smoke Probe (`lane_smoke` / `lanectl smoke`)**
   - Send a probe through the local edge ingress (`--tag <tag> --path /api/...`) and verify HTTP status, latency, and `trace_id`.
4. **Log Triage (`lane_logs_summary` -> `lane_logs_query`)**
   - Start with `logs-summary` to see `ERROR`/`WARN` counts and top exception signatures before querying detailed lines.
5. **Direct Scheduled Job Verification (`lane_xxl_list` -> `lane_xxl_trigger`)**
   - Scan and trigger `@XxlJob` handlers directly against the lane container without needing an external Admin console.
6. **Memory Hygiene (`lane_sleep` / `lanectl sleep`)**
   - Once verification finishes cleanly, sleep idle backend containers to reclaim host RAM while retaining built artifacts and port slots.
