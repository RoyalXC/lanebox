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

## 3 分钟 Spring Boot 演示与 MCP 接入

- **Spring Boot 3 轻量 Demo**：执行 `cd examples/spring-cloud-demo && docker compose up --build -d`（详见 [Demo 说明](./examples/spring-cloud-demo/README.md)），即可验证 `demo-order-service` 命中 `feat-order` 泳道、`demo-user-service` 通过 [spring-lane-starter](./adapters/spring-lane-starter/README.md) 自动回落基线，以及 `@XxlJob` 定时任务直连触发。
- **零依赖 MCP Server（Stdio）**：
  ```json
  {
    "mcpServers": {
      "lanebox": {
        "command": "python3",
        "args": ["-m", "mcp.server"],
        "env": { "LANEBOX_URL": "http://127.0.0.1:18099", "LANEBOX_TOKEN": "<token>" }
      }
    }
  }
  ```

## 版本路线

- **M0–M1（已完成）**：Clean-Room 独立立项、CI 脱敏守卫、`lanebox.yaml` 解析校验、SQLite 状态/审计/令牌/告警去重、6 大插件契约、Webhook 通知、防 SSRF 拨测与 Raycast 双主题看板。
- **M2（已完成）**：Maven/pnpm 构建流水线、Docker/SSH 节点调度与容器 `sleep`/`wake`、异步部署队列、Spring ConfigProxy/Nacos 适配器、XXL-JOB JVM 字节码扫描与回环代理、3 面板悬浮球工作台及可选 RocketMQ 插件。
- **M3（已完成）**：`adapters/spring-lane-starter/`、`examples/spring-cloud-demo/` 一键体验沙箱、零依赖 JSON-RPC `mcp/server.py` 与通用 `skills/lanebox-dev-loop/`。
- **M4 (`v0.1.0` 下一步)**：录制 60s 演示视频/GIF 并发布首个公开版本；**v0.2+** 按社区反馈扩展 Go/Python 构建器、Kafka 回放、K8s Deployment 驱动等。

## 开源协议

[Apache License 2.0](./LICENSE)
