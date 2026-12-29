from __future__ import annotations

from pathlib import Path
import unittest

from lanebox.config import (
    default_xmx_for_service,
    load_config,
    service_default_xmx_map,
    validate_config_dict,
)
from lanebox.yaml_lite import parse_yaml

REPO_ROOT = Path(__file__).resolve().parent.parent


class ConfigAndYamlTests(unittest.TestCase):
    def test_yaml_lite_features_and_errors(self) -> None:
        raw = """
project:
  name: "sample-app"
  ttl_days: 5
cluster:
  nodes:
    - id: node-1
      mode: local
      max_containers: 4
    - id: node-2
      mode: ssh
routing:
  tag_sources: [subdomain, header]
"""
        parsed = parse_yaml(raw)
        self.assertEqual(parsed["project"]["name"], "sample-app")
        self.assertEqual(parsed["project"]["ttl_days"], 5)
        self.assertEqual(len(parsed["cluster"]["nodes"]), 2)
        self.assertEqual(parsed["cluster"]["nodes"][0]["id"], "node-1")
        self.assertEqual(parsed["routing"]["tag_sources"], ["subdomain", "header"])

        with self.assertRaises(ValueError):
            parse_yaml("bad: \"unterminated\n")
        with self.assertRaises(ValueError):
            parse_yaml("\tkey: val\n")

    def test_yaml_lite_block_scalars(self) -> None:
        parsed = parse_yaml(
            """
literal: |
  first line
  second line
folded: >-
  hello
  world
keep: |+
  kept

stripped: |-
  no trailing newline
items:
  - |
    alpha
    beta
"""
        )
        self.assertEqual(parsed["literal"], "first line\nsecond line\n")
        self.assertEqual(parsed["folded"], "hello world")
        self.assertEqual(parsed["keep"], "kept\n\n")
        self.assertEqual(parsed["stripped"], "no trailing newline")
        self.assertEqual(parsed["items"], ["alpha\nbeta\n"])

    def test_example_config_valid_and_xmx_helpers(self) -> None:
        cfg = load_config(REPO_ROOT / "lanebox.example.yaml")
        self.assertEqual(cfg.project.name, "acme-test-lanes")
        self.assertEqual(cfg.routing.lane_header, "X-Lane-Tag")
        self.assertEqual(default_xmx_for_service(cfg, "auth-service"), "768m")
        self.assertEqual(default_xmx_for_service(cfg, "billing-service"), "1536m")
        self.assertEqual(default_xmx_for_service(cfg, "unlisted-service"), "1024m")
        self.assertEqual(
            service_default_xmx_map(cfg),
            {"auth-service": "768m", "billing-service": "1536m", "order-service": "1024m"},
        )

    def test_validation_rejects_bad_inputs(self) -> None:
        with self.assertRaises(ValueError):
            validate_config_dict({"project": {}})
        with self.assertRaises(ValueError):
            validate_config_dict(
                {
                    "project": {"base_domain": "lane.example.test"},
                    "services": {"backend": {"svc": {"default_xmx": "99999m"}}},
                }
            )
        with self.assertRaises(ValueError):
            validate_config_dict(
                {
                    "project": {"base_domain": "lane.example.test"},
                    "routing": {"lane_header": "Bad Header!"},
                }
            )
