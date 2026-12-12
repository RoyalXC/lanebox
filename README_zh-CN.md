# LaneBox

[English](./README.md)

[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](./LICENSE)
[![Python 3.11+ Zero-Deps](https://img.shields.io/badge/Python-3.11%2B%20%E9%9B%B6%E4%BE%9D%E8%B5%96-3776ab.svg)](./pyproject.toml)
[![Spring Boot 3 Starter](https://img.shields.io/badge/Spring%20Boot-3.x%20Starter-6db33f.svg)](./adapters/spring-lane-starter/README.md)
[![CI](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml/badge.svg)](https://github.com/RoyalXC/lanebox/actions/workflows/ci.yml)

**面向微服务研发团队与 AI Coding Agent 的轻量级旁路测试泳道 & 联调工作台。**

LaneBox 允许团队在不侵入共享 `test` K8s 集群和 CI 流水线的前提下，用 1~2 台普通 Docker 宿主机搭建旁路隔离泳道：**只构建和运行当前分支改动的那 1~2 个服务，其余未改动服务自动回落共享 test 基线。**

## 界面与工作台预览

**Raycast 风格纯黑暗色 / 浅色控制面看板**（支持一键休眠/唤醒、容器实时日志与 ERROR 签名摘要、边缘拨测、以及直连触发 `@XxlJob`）：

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
# 或直接拉取发布镜像：docker pull ghcr.io/royalxc/lanebox:v0.1.0

docker run -d --name lanebox-control \
  -p 18099:18099 \
  -e LANEBOX_ADMIN_TOKEN="dev-admin-token" \
  -v lanebox-data:/var/lib/lanebox \
  ghcr.io/royalxc/lanebox:v0.1.0
```

### 方式三：零依赖本地 Python 启动 & `lanectl` CLI

```bash
# 1. 校验声明式配置
python3 -m lanebox validate --config lanebox.example.yaml

# 2. 启动控制面服务
export LANEBOX_ADMIN_TOKEN="dev-admin-token"
python3 -m lanebox serve --config lanebox.example.yaml --host 127.0.0.1 --port 18099 --data-dir ./data

# 3. 通过 CLI 预检、拨测、触发定时任务或查日志
export LANEBOX_URL="http://127.0.0.1:18099"
export LANEBOX_TOKEN="dev-admin-token"
python3 cli/lanectl.py status --json
python3 cli/lanectl.py plan --repo . --json
python3 cli/lanectl.py smoke --tag feat-order --path /api/orders/1001 --json
python3 cli/lanectl.py xxl-trigger --service order-service --tag feat-order --handler orderSyncDemoJob --wait --json
```

### 方式四：零依赖 Stdio MCP Server（Claude Code / Cursor / Codex / Antigravity）

将纯标准库 `mcp/server.py`（12 个工具）接入 Coding Agent，配合 [skills/lanebox-dev-loop/SKILL.md](./skills/lanebox-dev-loop/SKILL.md) 使用：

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

### 方式五：生成 Edge Nginx 与局域网泛域名 TLS 证书

```bash
# 生成局域网开发 Root CA 与 *.lane.example.test 泛域名证书
./runtime/nginx/tls-ca.sh --domain lane.example.test --out-dir ./tls

# 根据 lanebox.yaml 渲染带 Header 染色与悬浮球注入的 Nginx 配置
python3 runtime/nginx/render_nginx.py --config lanebox.example.yaml --tls --out ./nginx.conf
```

## 版本路线

- **M0–M1（`v0.1.0` 已完成）**：Clean-Room 独立立项、CI 脱敏守卫、`lanebox.yaml` 解析校验、SQLite 状态/审计/令牌/告警去重、6 大插件契约、Webhook 通知、防 SSRF 拨测与 Raycast 双主题看板。
- **M2（`v0.1.0` 已完成）**：Maven/pnpm 构建流水线、Docker/SSH 节点调度与容器 `sleep`/`wake`、异步部署队列、Spring ConfigProxy/Nacos 适配器、XXL-JOB JVM 字节码扫描与回环代理、3 面板悬浮球工作台及可选 RocketMQ 插件。
- **M3（`v0.1.0` 已完成）**：`adapters/spring-lane-starter/`、`examples/spring-cloud-demo/` 3 分钟 Spring Boot 3 演示沙箱、零依赖 JSON-RPC `mcp/server.py` 与通用 `skills/lanebox-dev-loop/`。
- **M4（`v0.1.0` 已完成）**：Demo 一键预置数据与真实浏览器 QA 截图、根目录 `Dockerfile`、Nginx/TLS 渲染脚手架、看板交互弹窗以及自动化 GHCR 镜像与 GitHub Release 发布流水线。
- **v0.2+（规划中）**：Go / Python 构建器插件、Kafka 消息回放工作台、Kubernetes Deployment 运行时驱动。

## 开源协议

[Apache License 2.0](./LICENSE)
