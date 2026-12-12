# Security Policy

## Deployment Boundary

LaneBox is designed for **private engineering networks, VPN-protected test labs, and local developer sandboxes**. Do **not** expose the LaneBox control plane (`18099` by default) directly to the public internet without an authenticating reverse proxy and network ACLs.

## Built-in Security Controls

1. **Docker Socket & Command Hygiene**
   - All `service`, `tag`, `branch`, `node_id`, and `jvm_xmx` inputs are strictly validated against allowlists and DNS/slug regular expressions before invoking runtime scripts.
   - Node runtime drivers execute commands as fixed argument arrays (`shell=False`) and refuse unknown service identifiers.

2. **Loopback Internal Proxy Isolation**
   - Configuration-rewrite and job-callback proxy routes (`/internal/*`) are bound to loopback or explicit cluster worker CIDRs and reject forwarded external headers (`X-Forwarded-For`).

3. **SSRF Protection on Smoke Probes**
   - `POST /api/v1/smoke` forces every HTTP request against the configured local ingress base (`smoke_ingress_base`), overriding `Host` with `<tag>.<base_domain>` and overriding the configured `lane_header` to prevent spoofing.
   - Probe paths must start with a single `/`, and any scheme (`://`), protocol-relative prefix (`//`), whitespace, or `..` traversal segment is rejected with HTTP `400`.

4. **Secret Isolation & Hashing**
   - Personal API tokens (`lbt_...`) are stored only as salted/prefix-indexed SHA-256 digests in SQLite (`personal_tokens`); plaintext tokens are returned only at issuance time.
   - Downstream registry tokens, job-executor access tokens, and notification secrets are consumed server-side and never returned to browser clients or CLI status responses.

5. **Static Asset Containment**
   - Web assets under `/assets/*` enforce canonical `Path.resolve()` containment inside the package web directory.

## Reporting a Vulnerability

Please open a private security advisory on GitHub (or contact the maintainers privately) rather than disclosing unpatched vulnerabilities in public issues.
