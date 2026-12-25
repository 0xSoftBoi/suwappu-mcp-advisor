# Changelog

All notable changes to this repository are documented here.

## 2.1.0 — 2026-12-25

### Fixed

- the report no longer raises liquidity, concentration, or diversification findings from native-coin balances alone; it states the coverage gap, also in the model prompt;
- a missing 24-hour change is shown as unavailable instead of `+0.0%`, and a held coin without a USD price is named;
- a model-provider error no longer ends the run before the deterministic report.

### Changed

- `--quotes` prices the flagged holding, or the largest native holding while only native coins are reported;
- the tool table and public-tool list match the current server, including the `bank_*` tools, which the allowlist refuses;
- Bun 1.4.5, TypeScript 7.1.2, npm 11.21.3, and Python 3.13 in CI.

### Security

- the MCP endpoint must use HTTPS when the API key is sent, except on localhost;
- control characters are removed from server and model text before it is printed;
- `requests` and `urllib3` have patched minimum versions (`>=2.34.2` and `>=2.8.1`).

## 2.0.0 — 2026-08-07

### Added

- bounded MCP/model-provider operation deadlines;
- compiled CLI, high-severity dependency audit, non-root container, and CodeQL gates;
- operations and contributor runbooks.

### Changed

- TypeScript/Python client identity is now 2.0.0;
- non-2xx MCP/provider errors no longer copy raw upstream response bodies into operator errors;
- CI installs from the lockfile and verifies the distributable/container;
- the local read-only allowlist remains the explicit production authority boundary.

## 1.2.0

- MCP 2026-07-28 discovery with 2025-06-18 fallback, typed result handling, local tool policy, and product-economics guidance.
