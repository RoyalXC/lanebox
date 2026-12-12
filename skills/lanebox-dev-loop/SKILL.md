---
name: lanebox-dev-loop
description: Coding Agent workflow for LaneBox side-car microservice testing. Use after finishing feature code changes on a branch to run Git/SQL preflight, check node headroom, deploy only changed services into an isolated swimlane, run ingress smoke probes, inspect log summaries, trigger @XxlJob handlers, and sleep or tear down containers.
---

# LaneBox Dev-Test Loop

Use either the **LaneBox MCP Server** (`lanebox-mcp`, 18 tools) or the zero-dependency CLI (`cli/lanectl.py --json`) to validate feature branches against an isolated side-car swimlane without touching shared test CI or Kubernetes baseline deployments.

## Recommended Agent Verification Workflow

1. **Preflight & Node Headroom (`lane_plan`, `lane_nodes` / `lanectl plan`, `lanectl nodes`)**
   - Check uncommitted changes, normalized DNS lane tag, `behind_base_commits`, `sql_changes` (warn if migrations changed vs `main`), and available worker node RAM.
2. **Deploy Changed Service(s) (`lane_deploy` / `lanectl deploy --wait`)**
   - Deploy only the modified backend/frontend service(s) into the feature lane (protected branches `main`/`master` are rejected by default).
3. **Inspect Lane Matrix & Live Service Routes (`lane_matrix`, `lane_routes` / `lanectl lanes --tag <tag>`, `lanectl routes`)**
   - Confirm changed services hit the swimlane while untouched services automatically fall back to the shared baseline.
4. **End-to-End Smoke Probe (`lane_smoke` / `lanectl smoke --verify-service <svc>`)**
   - Send a probe through the local edge ingress (`--tag <tag> --path /api/...`) and optionally pass `--verify-service <service>` to correlate `trace_id` inside container logs alongside HTTP status and latency.
5. **Log Triage & Build Logs (`lane_job_log`, `lane_logs_summary` -> `lane_logs_query`)**
   - Inspect deployment logs with `lane_job_log` when builds/startups fail; start container triage with `logs-summary` before querying detailed lines. Also check installed extensions with `lane_plugins`.
6. **Direct Scheduled Job Verification (`lane_xxl_list` -> `lane_xxl_trigger`)**
   - Scan and trigger `@XxlJob` handlers directly against the lane container without needing an external Admin console.
7. **Memory & Lifecycle Hygiene (`lane_sleep`, `lane_renew`, `lane_teardown` / `lanectl sleep`, `lanectl teardown`)**
   - Put idle containers to sleep to reclaim RAM while keeping artifacts, extend TTL with `renew`, or tear down the entire lane when the feature ships.
