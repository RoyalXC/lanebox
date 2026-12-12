"""Config-gated RocketMQ workbench plugin with HTTP bridge or CLI tool delegation."""

from __future__ import annotations

from http import HTTPStatus
import json
import os
import shlex
import subprocess
from typing import Any, Callable
import urllib.error
import urllib.request

from ...config import LaneBoxConfig


class RocketMqWorkbenchPlugin:
    """Implements `WorkbenchPlugin` plus topic query and lane message replay via HTTP bridge or CLI."""

    plugin_id = "rocketmq"

    def __init__(
        self,
        cfg: LaneBoxConfig,
        *,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        self.cfg = cfg
        self._runner = runner
        self._opener = opener

    def _conf(self) -> dict[str, Any]:
        raw = self.cfg.adapters.get("rocketmq") or {}
        return raw if isinstance(raw, dict) else {}

    def is_enabled(self) -> bool:
        return bool(self._conf().get("enabled", False))

    def describe(self) -> dict[str, str]:
        return {
            "plugin_id": self.plugin_id,
            "name": "MQ Replay",
            "enabled": "true" if self.is_enabled() else "false",
        }

    def _call_bridge(
        self,
        action: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if not self.is_enabled():
            return int(HTTPStatus.NOT_IMPLEMENTED), {"error": "rocketmq adapter is disabled"}

        conf = self._conf()
        api_url = str(conf.get("replay_api_url") or "").strip().rstrip("/")
        tool_cmd = conf.get("tool_command")
        tok_env = str(conf.get("token_env") or "").strip()
        tok = str(os.environ.get(tok_env) or "").strip() if tok_env else ""

        if api_url:
            url = f"{api_url}/{action.lstrip('/')}"
            headers = {"Accept": "application/json"}
            if tok:
                headers["Authorization"] = f"Bearer {tok}"
            data: bytes | None = None
            if payload is not None and method != "GET":
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                headers["Content-Type"] = "application/json; charset=utf-8"
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener(req, timeout=10.0) as resp:
                    parsed = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                if isinstance(parsed, dict):
                    parsed.setdefault("ok", True)
                    return int(HTTPStatus.OK), parsed
                return int(HTTPStatus.OK), {"ok": True, "data": parsed}
            except urllib.error.HTTPError as exc:
                return int(exc.code), {"error": f"mq bridge HTTP {exc.code}"}
            except Exception as exc:
                return int(HTTPStatus.BAD_GATEWAY), {"error": f"mq bridge error: {str(exc)[:200]}"}

        if tool_cmd:
            cmd_parts = [str(x) for x in tool_cmd] if isinstance(tool_cmd, list) else shlex.split(str(tool_cmd))
            if not cmd_parts:
                return int(HTTPStatus.NOT_IMPLEMENTED), {"error": "rocketmq.tool_command is empty"}
            stdin_text = json.dumps(payload or {}, ensure_ascii=False)
            proc = self._runner(
                [*cmd_parts, action],
                input=stdin_text,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0:
                return int(HTTPStatus.BAD_GATEWAY), {
                    "error": (proc.stderr or proc.stdout or "rocketmq tool failed").strip()[:300]
                }
            try:
                parsed = json.loads((proc.stdout or "").strip() or "{}")
            except ValueError:
                parsed = {"raw": (proc.stdout or "").strip()}
            if isinstance(parsed, dict):
                parsed.setdefault("ok", True)
                return int(HTTPStatus.OK), parsed
            return int(HTTPStatus.OK), {"ok": True, "data": parsed}

        return int(HTTPStatus.NOT_IMPLEMENTED), {
            "error": "rocketmq.replay_api_url or tool_command is not configured"
        }

    def list_topics(self) -> tuple[int, dict[str, Any]]:
        return self._call_bridge("topics", method="GET")

    def query_messages(self, topic: str, *, tag: str = "", limit: int = 20) -> tuple[int, dict[str, Any]]:
        clean_topic = str(topic or "").strip()
        if not clean_topic:
            return int(HTTPStatus.BAD_REQUEST), {"error": "topic is required"}
        bounded = max(1, min(100, int(limit or 20)))
        return self._call_bridge(
            "query",
            method="POST",
            payload={"topic": clean_topic, "tag": str(tag or "").strip(), "limit": bounded},
        )

    def replay_message(
        self,
        topic: str,
        *,
        tag: str,
        msg_id: str = "",
        body: str = "",
        properties: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        clean_topic = str(topic or "").strip()
        clean_tag = str(tag or "").strip()
        if not clean_topic or not clean_tag:
            return int(HTTPStatus.BAD_REQUEST), {"error": "topic and tag are required"}
        props = dict(properties or {})
        props.setdefault(self.cfg.routing.lane_header, clean_tag)
        return self._call_bridge(
            "replay",
            method="POST",
            payload={
                "topic": clean_topic,
                "tag": clean_tag,
                "msg_id": str(msg_id or "").strip(),
                "body": str(body or ""),
                "properties": props,
            },
        )
