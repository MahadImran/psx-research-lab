# Sanitized Probe Output Boundary

Files in `probe-output/` (`probe_result.json` and `probe_result.md`) record **metadata-only** summaries from bounded source verification runs:

- UTC timestamp, execution mode, and adapter identifier
- Request counts and 24-hour budget counters
- SHA-256 content digests, record counts, execution latency (`duration_ms`), and field names/types

## Sanitization Rules

1. **No Raw Market Rows:** Never commit raw PSX price rows, full upstream responses, or bulk market dumps into `probe-output/` in the public repository.
2. **No Secrets:** Never record tokens, headers, cookies, session `_k` values, or secret URLs in probe reports.
3. **Local Runs:** When running local offline probes via `make probe`, output is directed to a temporary directory (`${TMPDIR:-/tmp}/psx-probe-output`) so tracked `probe-output/` artifacts are not unintentionally modified.
