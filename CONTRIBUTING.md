# Contributing to LaneBox

Thank you for helping improve **LaneBox**!

## Core Engineering Principles

1. **Zero Runtime Dependencies for Control Plane & CLI**: Keep `lanebox/` and `cli/lanectl.py` strictly within the Python 3.11+ standard library so operators can deploy anywhere without managing virtualenvs or compiled C extensions.
2. **No-Build Web Frontend**: Keep `lanebox/web/` in standard HTML/CSS and browser-native JS (`node --check` verified) without bundler complexity.
3. **Configuration-Driven, Never Hardcoded**: Never embed organization-specific domains, proprietary service names, or real credentials in source files or tests. Use `@example.test` / `@example.com` in fixtures.
4. **Plugin Contracts First**: New builders, registries, notifiers, or overlay panels should implement the protocols in `lanebox/plugins/base.py`.

## Local Development Workflow

```bash
# 1. Validate example configuration
python3 -m lanebox validate --config lanebox.example.yaml

# 2. Run hygiene checks (secret & blocklist scanner)
python3 scripts/hygiene_guard.py

# 3. Run full unit & HTTP integration tests
python3 -m unittest discover -s tests -v

# 4. Syntax-check shell & browser JS assets
bash -n runtime/lanectl-node.sh
node --check lanebox/web/js/theme.js lanebox/web/js/app.js lanebox/web/overlay/lane-overlay.js

# 5. Start a local control-plane instance for interactive testing
python3 -m lanebox serve --config lanebox.example.yaml --host 127.0.0.1 --port 18099 --data-dir ./data
```

## Pull Request Checklist

- All tests in `tests/` pass on Python 3.11+.
- `scripts/hygiene_guard.py` exits `0`.
- New CLI options support `--json` output for both humans and AI Coding Agents.
- Public endpoints validate inputs cleanly and enforce `AuthProvider` checks.
