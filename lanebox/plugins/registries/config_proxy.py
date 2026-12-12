"""Spring Cloud Config proxy rewriting adapter for isolated lane containers."""

from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Iterable

DEFAULT_XXL_ADMIN_KEYS = frozenset(
    {
        "xxl.job.admin.addresses",
        "xxl-job.adminaddresses",
        "xxl-job.admin-addresses",
        "xxl.job.adminaddresses",
    }
)


@dataclass(frozen=True)
class ConfigRewriteRule:
    match_key_regex: str
    rewrite: str


def flatten_config_dict(data: Any, prefix: str = "") -> dict[str, str]:
    """Flatten nested YAML dicts/lists into dotted/indexed Spring property key-value strings."""
    out: dict[str, str] = {}
    if data is None:
        return out
    if isinstance(data, dict):
        for raw_k, raw_v in data.items():
            k = str(raw_k).strip()
            if not k:
                continue
            next_prefix = f"{prefix}.{k}" if prefix else k
            out.update(flatten_config_dict(raw_v, next_prefix))
        return out
    if isinstance(data, (list, tuple)):
        if not prefix:
            return out
        for idx, item in enumerate(data):
            out.update(flatten_config_dict(item, f"{prefix}[{idx}]"))
        return out
    if prefix:
        if isinstance(data, bool):
            out[prefix] = "true" if data else "false"
        else:
            out[prefix] = str(data)
    return out


class SpringConfigProxyAdapter:
    """Rewrites upstream configuration properties so lane containers bind cleanly to local proxies."""

    name = "spring_config_proxy"

    def __init__(
        self,
        *,
        control_port: int = 18099,
        xxl_proxy_enabled: bool = True,
        rules: Iterable[ConfigRewriteRule] = (),
    ) -> None:
        self.control_port = int(control_port)
        self.xxl_proxy_enabled = xxl_proxy_enabled
        self.compiled_rules = [(re.compile(r.match_key_regex), r.rewrite) for r in rules]

    def _expand(self, template: str, *, service: str, tag: str) -> str:
        return (
            template.replace("${CONTROL_PORT}", str(self.control_port))
            .replace("${SERVICE}", service)
            .replace("${TAG}", tag)
        )

    def rewrite_properties(self, properties: dict[str, str], *, service: str, tag: str) -> dict[str, str]:
        """Return rewritten `{key: value}` pairs without mutating unrelated keys."""
        out: dict[str, str] = {}
        xxl_target = f"http://127.0.0.1:{self.control_port}/internal/xxl-proxy/{service}/{tag}"
        for raw_k, raw_v in properties.items():
            k = str(raw_k)
            v = str(raw_v)
            k_low = k.strip().lower()
            matched_custom = False
            for rx, tmpl in self.compiled_rules:
                if rx.search(k):
                    v = self._expand(tmpl, service=service, tag=tag)
                    matched_custom = True
                    break
            if not matched_custom and self.xxl_proxy_enabled and k_low in DEFAULT_XXL_ADMIN_KEYS:
                v = xxl_target
            out[k] = v
        return out

    def rewrite_property_sources(self, payload: dict[str, Any], *, service: str, tag: str) -> dict[str, Any]:
        """Rewrite a Spring Cloud Config response dictionary (`propertySources`)."""
        cloned = dict(payload)
        sources = payload.get("propertySources")
        if not isinstance(sources, list):
            return cloned
        new_sources: list[dict[str, Any]] = []
        for src in sources:
            if not isinstance(src, dict):
                new_sources.append(src)
                continue
            src_copy = dict(src)
            kv = src.get("source")
            if isinstance(kv, dict):
                str_kv = {str(k): str(v) for k, v in kv.items() if v is not None}
                src_copy["source"] = self.rewrite_properties(str_kv, service=service, tag=tag)
            new_sources.append(src_copy)
        cloned["propertySources"] = new_sources
        return cloned

    @staticmethod
    def inject_overrides(
        payload: dict[str, Any],
        *,
        service: str,
        tag: str,
        overrides: dict[str, str],
    ) -> dict[str, Any]:
        """Prepend high-priority per-(service, tag) overrides to `propertySources`."""
        clean_ov = {str(k).strip(): str(v) for k, v in (overrides or {}).items() if str(k).strip()}
        if not clean_ov:
            return payload
        cloned = dict(payload)
        sources = list(cloned.get("propertySources") or []) if isinstance(cloned.get("propertySources"), list) else []
        sources.insert(
            0,
            {
                "name": f"lanebox-override:{service}:{tag}",
                "source": clean_ov,
            },
        )
        cloned["propertySources"] = sources
        return cloned


def flat_dict_to_yaml(flat: dict[str, str]) -> str:
    """Serialize a flattened `{key: value}` config dictionary into clean YAML lines."""
    if not flat:
        return ""
    lines: list[str] = []
    for raw_k in sorted(flat):
        k = str(raw_k).strip()
        if not k:
            continue
        v = "" if flat[raw_k] is None else str(flat[raw_k])
        needs_quote = (
            v == ""
            or v[0].isspace()
            or v[-1].isspace()
            or any(ch in v for ch in (":", "#", "\n", "\r", "\"", "'", "{", "}", "[", "]"))
            or v.lower() in {"true", "false", "null", "~", "yes", "no", "on", "off"}
        )
        formatted_v = json.dumps(v, ensure_ascii=False) if needs_quote else v
        lines.append(f"{k}: {formatted_v}")
    return "\n".join(lines) + ("\n" if lines else "")
