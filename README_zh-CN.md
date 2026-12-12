# LaneBox

[English](./README.md)

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](./LICENSE)
[![Python 3.11+ Zero-Deps](https://img.shields.io/badge/Python-3.11%2B%20%E9%9B%B6%E4%BE%9D%E8%B5%96-3776ab.svg)](./pyproject.toml)
[![Spring Boot 3 Starter](https://img.shields.io/badge/Spring%20Boot-3.x%20Starter-6db33f.svg)](./adapters/spring-lane-starter/README.md)
[![CI](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml/badge.svg)](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml)

**面向微服务研发团队与 AI Coding Agent 的轻量级旁路测试泳道 & 联调工作台。**

LaneBox 允许团队在不侵入共享 `test` K8s 集群和 CI 流水线的前提下，用 1~2 台普通 Docker 宿主机搭建旁路隔离泳道：**只构建和运行当前分支改动的那 1~2 个服务，其余未改动服务自动回落共享 test 基线。**

## 界面与工作台预览

**Raycast 风格纯黑暗色 / 浅色控制面看板**（支持网页一键部署/下线、个人 Token 签发吊销、休眠/唤醒、容器日志与 ERROR 签名摘要、边缘拨测、节点内存监控与 `@XxlJob` 触发）：

![LaneBox Control Plane Dashboard (Raycast Dark)](./docs/assets/dashboard-dark.png)

**无样式侵入 Shadow DOM 页面内悬浮球工作台**（访问 `<tag>.<base_domain>` 自动注入，在被测页面内直查路由命中矩阵、容器日志并触发 `@XxlJob` 定时任务）：

![In-Page Shadow DOM Overlay - Routing Matrix](./docs/assets/demo-overlay-matrix.png)

![In-Page Shadow DOM Overlay - Live XXL-JOB Trigger](./docs/assets/demo-overlay-xxl.png)

## 核心优势

- **声明式配置 & 零三方运行时依赖**：控制面、CLI 与 Stdio MCP Server 均基于 Python 3.11+ 标准库（`http.server` + `sqlite3`），通过 `lanebox.yaml` 配置服务清单、分服务默认 `-Xmx`、插件与通知渠道。
- **省内存泳道生命周期**：按泳道 Tag 聚合实例视图，支持 TTL 续期（`+N` 天）、SQL 变更风险识别，以及 `sleep` / `wake` 休眠唤醒容器。
- **全链路泳道路由 + 零侵入诊断**：自带 Edge Nginx 模板、自签泛域名 TLS 脚手架与 [spring-lane-starter](./adapters/spring-lane-starter/README.md)，并内置 JVM `.class` 字节码扫描直连触发 `@XxlJob`。
- **AI-Native 工程闭环**：内置支持 `--json` 的 `lanectl` CLI、12 工具零依赖 MCP Server 与通用 Agent Skill，打通 `plan -> deploy -> smoke -> xxl -> logs -> sleep`。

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
# 或直接拉取发布镜像：docker pull ghcr.io/royalxc/lanebox:v0.2.0

docker run -d --name lanebox-control \
  -p 18099:18099 \
  -e LANEBOX_ADMIN_TOKEN="dev-admin-token" \
  -v lanebox-data:/var/lib/lanebox \
  ghcr.io/royalxc/lanebox:v0.2.0
```

### 方式三：零依赖本地 Python 启动 & `lanectl` CLI

```bash
# 1. 校验声明式配置
python3 -m lanebox validate --config lanebox.example.yaml

# 2. 启动控制面服务（内置后台健康同步与 TTL 自动回收巡检）
export LANEBOX_ADMIN_TOKEN="dev-admin-token"
python3 -m lanebox serve --config lanebox.example.yaml --host 127.0.0.1 --port 18099 --data-dir ./data

# 3. 通过 CLI 查节点内存、部署分支、拨测、触发定时任务、管理 Token 或一键下线
export LANEBOX_URL="http://127.0.0.1:18099"
export LANEBOX_TOKEN="dev-admin-token"
python3 cli/lanectl.py nodes --json
python3 cli/lanectl.py plan --repo . --json
python3 cli/lanectl.py deploy --service order-service --branch feat/order-discount --wait --json
python3 cli/lanectl.py smoke --tag feat-order-discount --path /api/orders/1001 --json
python3 cli/lanectl.py xxl-trigger --service order-service --tag feat-order-discount --handler orderSyncDemoJob --wait --json
python3 cli/lanectl.py tokens --action issue --operator alice --label dev
python3 cli/lanectl.py teardown --tag feat-order-discount
```

### 方式四：零依赖 Stdio MCP Server（Claude Code / Cursor / Codex / Antigravity）

将纯标准库 `mcp/server.py`（**15 个工具**，涵盖 `lane_deploy`、`lane_teardown`、`lane_nodes`、`lane_smoke`、`lane_logs_summary`、`lane_xxl_trigger`、`lane_sleep`、`lane_wake`、`lane_renew`）接入 Coding Agent，配合 [skills/lanebox-dev-loop/SKILL.md](./skills/lanebox-dev-loop/SKILL.md) 使用：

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

### 方式五：Edge Nginx、配置中心代理与后台巡检

- 生成局域网 Root CA 证书并按 `lanebox.yaml` 渲染 Edge Nginx 配置：
  ```bash
  ./runtime/nginx/tls-ca.sh --domain lane.example.test --out-dir ./tls
  python3 runtime/nginx/render_nginx.py --config lanebox.example.yaml --tls --out ./nginx.conf
  ```
- 内置回环代理 `/internal/config-proxy/<service>/<tag>/<path>`：透明改写 Spring Cloud Config `propertySources`（注入 XXL-JOB 代理地址与 Nacos 元数据），并在服务端安全缓存 `accessToken`（同时支持 `/proc/<pid>/fd` 动态端口探测兜底）。
- 内置 `LaneMonitor` 后台巡检线程：定期同步容器存活/OOM 状态、推送 TTL 到期前提醒、自动清理过期泳道容器，并按冷却窗口推送宿主机低内存告警。

## 版本路线

- **M0–M4（`v0.1.0` 已完成）**：Clean-Room 立项、`lanebox.yaml`、SQLite 状态/审计/Token、Raycast 双主题看板、Shadow DOM 悬浮球、Spring Boot 3 Starter 与 3 分钟演示沙箱、Edge Nginx/TLS 脚手架与 GHCR 自动化发版。
- **M5（`v0.2.0` 已完成）**：完整端到端 `DeployWorker`（Git Worktree 同步 -> Maven/pnpm 增量构建 -> 内存感知调度 -> `docker run` 与健康等待）、泳道/单服务下线销毁、本地与 SSH 节点真实内存探活、`LaneMonitor` 后台巡检与到期回收、`/internal/config-proxy/` + XXL `accessToken` 缓存与 PID 端口发现、看板 `+ Deploy` / `Teardown` / `Tokens` 界面以及 15 工具 MCP / CLI 齐平。
- **v0.3+（规划中）**：Go / Python 构建器插件、Kafka 消息回放工作台、Kubernetes Deployment 运行时驱动。

## 开源协议

[Apache License 2.0](./LICENSE)
