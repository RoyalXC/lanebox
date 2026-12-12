# LaneBox

[English](./README.md)

**面向微服务研发团队与 AI Coding Agent 的轻量级旁路测试泳道 & 联调工作台。**

LaneBox 允许团队在不侵入共享 `test` K8s 集群和 CI 流水线的前提下，用 1~2 台普通 Docker 宿主机搭建旁路隔离泳道：**只构建和运行当前分支改动的那 1~2 个服务，其余未改动服务自动回落共享 test 基线。**

## 核心特性（规划与当前 M1 进度）

- **声明式配置 & 零三方运行时依赖**：控制面与 CLI 仅使用 Python 3.11+ 标准库（`http.server` + `sqlite3`），通过 `lanebox.yaml` 配置服务清单、分服务默认 `-Xmx`、插件与通知渠道。
- **省内存泳道生命周期**：按 `GRAY_TAG` 聚合的泳道视图，支持 TTL 续期（`+N` 天）、SQL 变更风险提示，以及 `sleep` / `wake` 休眠唤醒容器。
- **Raycast 纯黑暗色 / 浅色双主题看板 & 页面悬浮球工作台**：无构建前端（No-Build ES/CSS），内置安全域名拨测（`smoke`）与可注入被测前端页面的 Shadow DOM 悬浮工作台（`lane-overlay.js`）。
- **AI-Native 工程闭环**：内置标准 `lanectl` CLI（支持 `--json` 机器输出），后续补齐 MCP Server 与通用 Agent Skill，打通 `plan -> deploy -> smoke -> logs -> sleep`。

## 快速体验（M1 控制面内核）

```bash
# 1. 校验配置文件
python3 -m lanebox validate --config lanebox.example.yaml

# 2. 本地启动控制面（零外部依赖）
export LANEBOX_ADMIN_TOKEN="dev-admin-token"
python3 -m lanebox serve --config lanebox.example.yaml --host 127.0.0.1 --port 18099 --data-dir ./data

# 3. 使用 CLI 检查状态与预检当前分支
export LANEBOX_URL="http://127.0.0.1:18099"
export LANEBOX_TOKEN="dev-admin-token"
python3 cli/lanectl.py status
python3 cli/lanectl.py plan --repo .
```

打开浏览器访问 `http://127.0.0.1:18099` 即可查看 LaneBox 控制台。

## 版本路线

- **M0–M1（当前已完成骨架与核心内核）**：Clean-Room 独立立项、CI 脱敏守卫、`lanebox.yaml` 解析校验、SQLite 状态/审计/令牌/告警去重、6 大插件契约、Webhook 通知、入口防 SSRF 拨测、看板与 Shadow DOM 悬浮球原型。
- **M2**：Maven/pnpm 构建流水线、多节点 `sleep`/`wake` 容器驱动、Nacos / ConfigProxy 适配器、XXL-JOB / RocketMQ 工作台插件。
- **M3**：`examples/spring-cloud-demo/`（真实轻量 Spring Boot 3 微服务栈 + `spring-lane-starter` + `@XxlJob` 演示）与 `LaneBox MCP Server`。
- **M4 (`v0.1.0`)**：首版公开发布；**v0.2+** 按社区反馈扩展 Go/Python 构建器、Kafka 回放、K8s Deployment 驱动等。

## 开源协议

[Apache License 2.0](./LICENSE)
