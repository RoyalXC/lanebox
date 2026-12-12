## Summary
<!-- Briefly describe what this PR changes and why. -->

## Type of Change
- [ ] Control plane (`lanebox/`)
- [ ] Web dashboard / Shadow DOM overlay (`lanebox/web/`)
- [ ] Plugin adapter (`builders/`, `registries/`, `jobs/`, `notifiers/`)
- [ ] Spring starter / Demo / CLI / MCP / Docs

## Verification Checklist
- [ ] `python3 scripts/hygiene_guard.py` passed (no secrets or org-specific strings)
- [ ] `python3 -m unittest discover -s tests -v` passed
- [ ] `bash -n` and `node --check` passed for modified scripts/JS
- [ ] Auth, SSRF guards, and `--json` CLI output preserved where applicable
