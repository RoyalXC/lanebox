# LaneBox

[English](./README.md)

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](./LICENSE)
[![Release](https://img.shields.io/github/v/release/RoyalXC/lanebox)](https://github.com/RoyalXC/lanebox/releases)
[![Python 3.11+ Zero-Deps](https://img.shields.io/badge/Python-3.11%2B%20%E9%9B%B6%E4%BE%9D%E8%B5%96-3776ab.svg)](./pyproject.toml)
[![Spring Boot 3 Starter](https://img.shields.io/badge/Spring%20Boot-3.x%20Starter-6db33f.svg)](./adapters/spring-lane-starter/README.md)
[![CI](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml/badge.svg)](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml)

**面向微服务研发团队与 AI Coding Agent 的轻量级旁路测试泳道 & 联调工作台。**

LaneBox 允许团队在不侵入共享 `test` K8s 集群和 CI 流水线的前提下，用 1~2 台普通 Docker 宿主机搭建旁路隔离泳道：**只构建和运行当前分支改动的那 1~2 个服务，其余未改动服务自动回落共享 test 基线。**

## 界面与工作台预览

**全链路交互演示**（基线对比特性泳道路由 -> 页面内 Shadow DOM 悬浮球直查路由/日志/触发 `@XxlJob` -> Raycast 纯黑控制面实时拨测）：

![LaneBox Live Interactive Demo](./docs/assets/lanebox-demo.gif)

**Raycast 风格纯黑暗色 / 浅色控制面看板**（支持网页一键部署/下线、个人 Token 签发吊销、休眠/唤醒、容器日志与 ERROR 签名摘要、边缘拨测、节点内存监控与 `@XxlJob` 触发）：

![LaneBox Control Plane Dashboard (Raycast Dark)](./docs/assets/dashboard-dark.png)

**无样式侵入 Shadow DOM 页面内悬浮球工作台**（访问 `<tag>.<base_domain>` 自动注入，在被测页面内直查路由命中矩阵、容器日志并触发 `@XxlJob` 定时任务）：

![In-Page Shadow DOM Overlay - Routing Matrix](./docs/assets/demo-overlay-matrix.png)

![In-Page Shadow DOM Overlay - Live XXL-JOB Trigger](./docs/assets/demo-overlay-xxl.png)

## 为什么选择 LaneBox？

| 研发痛点 | 共享 `test` 环境 | 重型服务网格 (Istio / MSE) | 本机隧道 (Telepresence / Mirrord) | LaneBox |
| :--- | :--- | :--- | :--- | :--- |
| **泳道隔离与可分享链接** | 多分支互相覆盖、频繁互相污染 | 依赖复杂 `VirtualService` 配置 | 开发者电脑合盖/断网即失效 | 常驻 `<tag>.lane.example.test`，自动过期与回落基线 |
| **部署门槛与运行时依赖** | 受制于共享 CI 与 K8s 发版 | 侵入共享 K8s 控制面 | 需向每名开发者开放 K8s 权限 | 单机 Docker + **Python 3.11+ 纯标准库零三方依赖** |
| **内存与打包效率** | 整套环境全量常驻 | Sidecar 与控制面内存开销高 | 消耗开发者本地笔记本内存 | 分服务 `-Xmx` 限额 + Fast-Patch 增量包 + `sleep` / `wake` |
| **开发者联调工作台** | 无（手翻日志/手工转发） | 仅负责流量路由 | 仅限本地 IDE 断点调试 | 无侵入 Shadow DOM 悬浮球（路由矩阵 / 日志 / `@XxlJob` / MQ） |
| **AI Coding Agent 闭环** | 并发修改同一环境极易冲突 | 缺少标准 Agent 验收接口 | 仅有命令行隧道 | 内置 **18 工具 Stdio MCP** + `--json` CLI（`plan -> smoke -> sleep`） |
| **存量平台迁移成本** | 全量替换风险高 | 改造成本高 | 仅作临时个人替代 | **Strangler-Fig** `http_overrides` / `startup_hooks` / `deploy_executor` |

## 系统架构

```mermaid
flowchart LR
    Client["研发 / 测试 / AI Coding Agent"] --> Edge["Edge Nginx & TLS (*.lane.example.test)"]
    Edge -->|"注入 X-Lane-Tag 与悬浮球"| SvcA["order-service (泳道: feat-x)"]
    Edge -->|"未部署服务自动回落基线"| BaseB["auth-service (共享 baseline)"]
    Control["LaneBox 控制面 (Python 零依赖内核)"] -->|"调度 / 休眠 / 唤醒"| SvcA
    Control -->|"边缘拨测与链路日志"| Edge
    Control -->|"直连 Beat / Run / Log"| SvcA
    Control -->|"告警卡片"| Notify["飞书 / Slack / Webhook"]
```

## 核心优势

- **声明式配置 & 零三方运行时依赖**：控制面、CLI 与 Stdio MCP Server 均基于 Python 3.11+ 标准库（`http.server` + `sqlite3`），通过 `lanebox.yaml` 配置服务清单、分服务默认 `-Xmx`、插件与通知渠道。
- **省内存泳道生命周期**：按泳道 Tag 聚合实例视图，支持 TTL 续期（`+N` 天）、SQL 变更风险识别，以及 `sleep` / `wake` 休眠唤醒容器。
- **全链路泳道路由 + 零侵入诊断**：自带 Edge Nginx 模板、自签泛域名 TLS 脚手架与 [spring-lane-starter](./adapters/spring-lane-starter/README.md)，并内置 JVM `.class` 字节码扫描直连触发 `@XxlJob`。
- **AI-Native 工程闭环**：内置支持 `--json` 的 `lanectl` CLI、18 工具零依赖 MCP Server 与通用 Agent Skill，打通 `plan -> deploy -> job-log -> routes -> smoke --verify-service -> xxl -> logs -> sleep`。

## 快速开始

### 方式一：3 分钟运行 Spring Boot 3 演示沙箱（推荐）

一键启动包含 `demo-gateway`、泳道分支版 `demo-order-service (feat-order)` 与基线版 `demo-user-service (baseline)` 的完整微服务栈：

```bash
cd examples/spring-cloud-demo
docker compose up --build -d
```

- **控制台看板**：打开 `http://127.0.0.1:18099/?token=demo-admin-token`
- **泳道入口**：打开 `http://feat-order.localhost:8088`（`demo-order-service` 命中 `feat-order`，下游 `demo-user-service` 自动回落共享基线）
- **基线入口**：打开 `http://baseline.localhost:8088`
- **悬浮球联调**：点击页面右下角 **LANE: feat-order** 浮标，直接查看路由矩阵、拉取实时日志或触发 `@XxlJob("orderSyncDemoJob")`。详见 [Demo 说明](./examples/spring-cloud-demo/README.md)。

### 方式二：Docker 容器化启动控制面

```bash
docker build -t lanebox:local .
# 或直接拉取发布镜像：docker pull ghcr.io/royalxc/lanebox:v0.6.0

docker run -d --name lanebox-control \
  -p 18099:18099 \
  -e LANEBOX_ADMIN_TOKEN="dev-admin-token" \
  -v lanebox-data:/var/lib/lanebox \
  ghcr.io/royalxc/lanebox:v0.6.0
```

### 方式三：零依赖本地 Python 启动 & `lanectl` CLI

```bash
# 1. 一键生成并校验声明式配置
python3 -m lanebox init --project my-app --domain lane.example.test --out lanebox.yaml
python3 -m lanebox validate --config lanebox.yaml

# 2. 启动控制面服务（内置后台健康同步、TTL 回收与已合并分支清理巡检）
export LANEBOX_ADMIN_TOKEN="dev-admin-token"
python3 -m lanebox serve --config lanebox.yaml --host 127.0.0.1 --port 18099 --data-dir ./data

# 3. 通过 CLI 查节点内存、实时路由、部署分支、链路拨测、触发定时任务、管理 Token 或一键下线
export LANEBOX_URL="http://127.0.0.1:18099"
export LANEBOX_TOKEN="dev-admin-token"
python3 cli/lanectl.py nodes --json
python3 cli/lanectl.py routes --json
python3 cli/lanectl.py plugins --json
python3 cli/lanectl.py plan --repo . --json
python3 cli/lanectl.py deploy --service order-service --branch feat/order-discount --wait --json
python3 cli/lanectl.py job-log --job-id <job_id> --json
python3 cli/lanectl.py smoke --tag feat-order-discount --path /api/orders/1001 --verify-service order-service --json
python3 cli/lanectl.py xxl-trigger --service order-service --tag feat-order-discount --handler orderSyncDemoJob --wait --json
python3 cli/lanectl.py tokens --action issue --operator alice --label dev
python3 cli/lanectl.py teardown --tag feat-order-discount
```

### 方式四：零依赖 Stdio MCP Server（Claude Code / Cursor / Codex / Antigravity）

将纯标准库 `mcp/server.py`（**18 个工具**，涵盖 `lane_deploy`、`lane_job_log`、`lane_teardown`、`lane_nodes`、`lane_routes`、`lane_plugins`、`lane_smoke`、`lane_logs_summary`、`lane_xxl_trigger`、`lane_sleep`、`lane_wake`、`lane_renew`）接入 Coding Agent，配合 [skills/lanebox-dev-loop/SKILL.md](./skills/lanebox-dev-loop/SKILL.md) 使用：

```json
{
  "mcpServers": {
    "lanebox": {
      "command": "python3",
      "args": ["-m", "mcp.server"],
      "env": {
        "LANEBOX_URL": "http://127.0.0.1:18099",
        "LANEBOX_TOKEN": "<token>"
      }
    }
  }
}
```

### 方式五：Edge Nginx、企业插件扩展包与生产部署指南

- 生成局域网 Root CA 证书，并按 `lanebox.yaml` 与已部署前端静态目录渲染 Edge Nginx 配置（支持 `404` 自动回落基线网关及 `--extra-head-script` / `--extra-include` 扩展注入）：
  ```bash
  ./runtime/nginx/tls-ca.sh --domain lane.example.test --out-dir ./tls
  python3 runtime/nginx/render_nginx.py --config lanebox.example.yaml --tls --frontends-root ./frontends --out ./nginx.conf
  ```
- 通过 `plugins.modules`、`ForwardAuthProvider`（`forward_auth` / `hybrid`）、ABI 守卫 `maven_fast_patch`、`GitLabMergeDetector` / `GitHubMergeDetector`、持久化任务日志与 SSE 流、`artifact_gc`、Nacos soak 校验及 RocketMQ HTTP/CLI 桥接，实现企业零侵入扩展，详见 [`docs/PLUGINS.md`](./docs/PLUGINS.md)。
- 内置 `LaneMonitor` 后台巡检线程：同步容器存活/OOM 状态、推送 TTL 临期告警、支持宽限期自动清理已合并分支（`merged_grace_minutes`）并自动执行产物配额 GC。
- 生产级 systemd 服务单元与多机部署手册详见 [`deploy/lanebox.service`](./deploy/lanebox.service) 与 [`docs/PRODUCTION.md`](./docs/PRODUCTION.md)。

## 版本路线与变更日志

- **M0–M4（`v0.1.0` 已完成）**：Clean-Room 立项、`lanebox.yaml`、SQLite 状态/审计/Token、Raycast 双主题看板、Shadow DOM 悬浮球、Spring Boot 3 Starter 与 3 分钟演示沙箱、Edge Nginx/TLS 脚手架与 GHCR 自动化发版。
- **M5（`v0.2.0` 已完成）**：完整端到端 `DeployWorker`、泳道销毁、本地与 SSH 节点真实内存探活、`LaneMonitor` 后台巡检、`/internal/config-proxy/` + XXL `accessToken` 缓存与 PID 端口发现、看板 `+ Deploy` / `Teardown` / `Tokens` 界面与 MCP/CLI 齐平。
- **M6（`v0.3.0` 已完成）**：多节点 SSH `scp` 产物分发与清理、`network_mode: bridge|host`、`custom_shell` 构建器、`lanebox init` 脚手架、`auto_teardown_merged`、Trace 关联拨测（`smoke --verify-service`）、零 Nacos 动态路由（`LaneServiceRouter` + JUnit 5 测试）、前端静态兜底渲染、systemd 单元与生产部署文档。
- **M7（`v0.4.0` 已完成）**：企业可插拔扩展体系（`PluginRegistry` + `plugins.modules` + `/api/v1/ext/<plugin>/*`）、`ForwardAuthProvider`、Java ABI 守卫 `maven_fast_patch`、持久化构建日志与 SSE 实时流、产物配额 `artifact_gc`、GitLab/GitHub MR/PR 合并检测与宽限期、`--dns`/`--add-host`/卷挂载与 `ContainerHook`、Nacos soak 校验、RocketMQ 桥接、Nginx 扩展脚本注入、**18 工具 MCP** 与 [`docs/PLUGINS.md`](./docs/PLUGINS.md)。
- **`v0.4.1`（已完成）**：Strangler-Fig 企业渐进式兼容扩展钩子（`http_overrides`、`http_fallbacks`、`startup_hooks`、`deploy_executor`）、支持配置自定义容器前缀（`cluster.container_prefix`）以直接兼容既有平台运行中容器，并新增 `/lanebox` 专属控制台共存路由。
- **`v0.5.0`（已完成）**：通用按服务+泳道 Spring Config 配置覆写（`GET/POST/DELETE /api/v1/config/*`、`lanectl config`、**20 工具 MCP** 新增 `lane_config_get`/`lane_config_set`）、`/internal/config-proxy-svc/` 兼容路径、多模块解包 `BOOT-INF/lib/*.jar` `@XxlJob` 字节码扫描与冷启动配置中心 `accessToken` 拉取、容器重启接口、控制台 Config/Restart/MQ/前端实例面板，以及 `plugins.extra_dashboard_scripts`。
- **`v0.6.0`（已完成）**：控制台全面升级为 Raycast 纯黑/浅色视觉体系（吸顶半透明顶栏、带水位条的宿主机与 24h 发布概览、SSE 容器日志流与构建日志实时弹窗、任务失败一键重试、任务/审计后端分页与搜索过滤、泳道路由矩阵弹窗、行操作防裁剪 Popover 与 Toast 提示、Spring Config 基线脱敏查看与 `/actuator/refresh` 热刷新），增强节点遥测并放开任务/审计列表查询上限。详见 [`CHANGELOG.md`](./CHANGELOG.md)。
- **未来规划**：Go / Python / Node.js 原生框架适配器、Kafka 消息桥接与 Kubernetes Deployment 运行时驱动。

## 参与贡献

欢迎提交 PR 或 Issue 共建！LaneBox 控制面与 CLI 坚持**仅使用 Python 3.11+ 标准库（零三方依赖）**，并通过标准插件槽位扩展生态能力：

- 开发规范与本地测试流程详见 [`CONTRIBUTING.md`](./CONTRIBUTING.md) 与 [`docs/PLUGINS.md`](./docs/PLUGINS.md)；
- 推荐从带有 [`good first issue`](https://github.com/RoyalXC/lanebox/labels/good%20first%20issue) 标签的社区任务入手。

## 开源协议

[Apache License 2.0](./LICENSE)
