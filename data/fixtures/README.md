# Synthetic Test Fixtures

All files in `data/fixtures/` are **synthetic test fixtures only**, created strictly for offline unit tests, schema validation, and local development:

- `snapshot.json`
- `eod_bars.json`
- `indices.json`
- `intraday_ticks.json`
- `symbols.json`
- `malformed.json`
- `malformed_comprehensive.json`
- `partial_coverage.json`
- `error_429.json`
- `error_503.json`

## Data Boundary & Prohibition Notice

1. **No Real Market Archives or Secrets:** These files contain fabricated/synthetic sample payloads and error stubs. They do not contain authorized PSX historical archives, private user data, or credentials.
2. **Never Use in Production:** Fixture payloads must never be served as production market data, used as silent fallback values when upstream sources fail, or substituted for verified exchange rates (Requirement R-23 forbids any hardcoded, default, or fixture USD/PKR rate in production).
3. **Private Archive Separation:** Real collected PSX market payloads and manifests belong exclusively in the private archive repository (`MahadImran/psx-research-data`) and private authenticated Cloudflare D1/KV stores.
