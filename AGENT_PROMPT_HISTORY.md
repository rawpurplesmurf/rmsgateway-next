# RMS Gateway Next — Agent Prompt & Interaction History

This document maintains a chronological record of all AI coding agent tasks, user instructions, architectural decisions, code modifications, test outcomes, and Code Wizard reviews for the **`rmsgateway-next`** repository.

---

## Task #1: Initial Asyncio KISS/AX.25 Transparent Proxy, Station ID, CMS Channel Reporter & Web Dashboard

- **Date**: 2026-04-06
- **Status**: Completed (Commit: `bd580d5`)
- **User Intent**: Build a modern, lightweight asyncio-based Winlink RMS VHF/UHF packet gateway (`rmsgateway-next`) connecting a Direwolf KISS TNC over TCP (`8011`) to Winlink CMS (`cms.winlink.org:8772`), with FCC Part 97.119 station ID beaconing, Winlink channel map registration (`api.winlink.org`), and a real-time web status dashboard.
- **Key Decisions & Actions**:
  1. Implemented `KissClient` (`src/rmsgateway/kiss/client.py`) for asynchronous KISS TCP framing (`FEND=0xC0`, `FESC=0xDB`) with automatic exponential backoff reconnection (`2s` to `60s`).
  2. Implemented `AX25Session` (`src/rmsgateway/ax25/session.py`) handling modulo-8 connected-mode AX.25 (`SABM`, `UA`, `DISC`, `DM`, `I`, `RR`, `RNR`, `REJ`) and `StationID` (`src/rmsgateway/station_id.py`) broadcasting UI identification frames every 9 minutes.
  3. Implemented `ChannelReporter` (`src/rmsgateway/cms/channel.py`) reporting active gateway frequency (`144.930 MHz`), grid square (`CN86rx`), and service code (`PUBLIC`) every 30 minutes via `POST http://api.winlink.org:80/channel/add`.
  4. Implemented `WebApp` (`src/rmsgateway/web/app.py`) serving a live dark-mode dashboard (`/`), `/sessions` JSON API, `/events` Server-Sent Events stream, and `/metrics` Prometheus endpoint.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/main.py`, `src/rmsgateway/config.py`, `src/rmsgateway/station_id.py`
  - `src/rmsgateway/kiss/client.py`, `src/rmsgateway/ax25/session.py`, `src/rmsgateway/proxy/session.py`, `src/rmsgateway/cms/channel.py`, `src/rmsgateway/web/app.py`
  - `Dockerfile`, `Makefile`, `pyproject.toml`, `requirements.txt`, `requirements-dev.txt`, `.env.example`, `README.md`, `CHANGELOG.md`
  - `docs/architecture.md`, `docs/ax25_state_machine.md`, `docs/configuration.md`, `docs/operations.md`

---

## Task #2: Rolling FrameLog & EventLog Buffers, SSE Dashboard Updates & Unit Test Suite

- **Date**: 2026-04-06
- **Status**: Completed (Commits: `e083da4`, `d512082`, `d993da9`, `4d3f672`, `5aa1e97`)
- **User Intent**: Add live visibility into raw AX.25 frames and gateway events (Station ID beacons and Winlink API registrations) on the web dashboard, fix empty-buffer truthiness bugs, and establish a comprehensive unit test suite with $>90\%$ coverage.
- **Key Decisions & Actions**:
  1. Created `FrameLog` (`src/rmsgateway/frame_log.py`, rolling 200-frame deque) and `EventLog` (`src/rmsgateway/event_log.py`, rolling 100-event deque) exposed at `/frames` and `/gateway-events`.
  2. Implemented `__bool__ -> True` on both `FrameLog` and `EventLog` to prevent empty `deque` instances from evaluating as falsy in `if self.event_log:` guards (which previously caused the first station beacon and CMS channel registration to be silently skipped).
  3. Added 210+ unit tests across 11 test modules covering AX.25 framing, KISS byte stuffing, proxy sessions, CMS channel reporting, station ID beaconing, and web endpoints.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/frame_log.py`, `src/rmsgateway/event_log.py`, `src/rmsgateway/web/app.py`, `src/rmsgateway/station_id.py`, `src/rmsgateway/cms/channel.py`
  - `tests/test_ax25_session.py`, `tests/test_cms_channel.py`, `tests/test_config.py`, `tests/test_event_log.py`, `tests/test_frame_log.py`, `tests/test_gateway_events_web.py`, `tests/test_kiss_client.py`, `tests/test_main.py`, `tests/test_proxy_session.py`, `tests/test_station_id.py`, `tests/test_web.py`

---

## Task #3: AX.25 v2.2 C-Bit Complement Encoding, PID `0xF0` & Half-Duplex 1200-Baud ARQ Fixes

- **Date**: 2026-05-05
- **Status**: Completed (Commits: `2ba7ba9`, `deaa5f8`, `567b7a0`, `f9f5b10`)
- **User Intent**: Diagnose and fix RF packet connection failures with WoAD / UV-PRO clients where outbound frames were ignored by remote TNCs or collided on the half-duplex 1200-baud VHF channel.
- **Key Decisions & Actions**:
  1. Fixed AX.25 v2.2 address SSID byte encoding (`_encode_addr`): set reserved R-bits (`0x60`) and proper Command/Response C-bit complements (`dest C=1, src C=0` for Command frames `I`/`SABM`/`DISC`; `dest C=0, src C=1` for Response frames `UA`/`DM`/`RR`/`RNR`/`REJ`).
  2. Fixed I-frame header construction to always include `PID = 0xF0` (No Layer 3 protocol) before payload bytes.
  3. Tuned half-duplex ARQ timers for 1200-baud VHF packet: increased `T1_SECS` from `3.0s` to `7.0s`, added `T2 = 0.5s` delayed `RR` ACK timer so burst I-frames are acknowledged in a single `RR` after channel quiet, added immediate `REJ` on out-of-sequence I-frames (`ns != v_r`), and added a 500ms `SABM` deduplication guard.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/ax25/session.py`, `src/rmsgateway/main.py`
  - `tests/test_ax25_session.py`

---

## Task #4: Winlink B2F Gateway Protocol Implementation for WoAD

- **Date**: 2026-05-05
- **Status**: Completed (Commits: `18f8dc7`, `d17865e`, `4f8bdba`, `8a8c38b`)
- **User Intent**: Resolve WoAD hanging after `[WL2K-...-B2FIHM$]` banner exchange because CMS port `8772` is a Telnet server rather than a native B2F gateway, and ensure clean session resets when a client reconnects mid-transfer.
- **Key Decisions & Actions**:
  1. Upgraded `ProxySession` (`src/rmsgateway/proxy/session.py`) from a raw byte pipe to a Winlink B2F protocol gateway: sends `[WL2K-5.0-B2FWIHJM$]` and `PQ: ...\r` challenge + `>` prompt, parses client `FC`/`FF`/`FQ`/`FS` commands, validates B2F checksum (`sum(proposal_bytes) % 256`), reads compressed message streams (`STX`/`ETX`/`EOT`), and returns `FF` / `FQ` cleanly.
  2. Added `AX25Session.pause_t1()` and `resume_t1()` during multi-frame message reception (`FS +`) so gateway `T1` retransmissions do not collide with the client's continuous uplink transmission.
  3. Added `KissClient.flush_tx()` and re-`SABM` teardown in `Gateway._on_kiss_frame` so stale queued TX frames are purged immediately when a radio client initiates a new connection.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/proxy/session.py`, `src/rmsgateway/ax25/session.py`, `src/rmsgateway/kiss/client.py`, `src/rmsgateway/main.py`
  - `tests/test_proxy_session.py`, `tests/test_ax25_session.py`, `tests/test_main.py`

---

## Task #5: Code Wizard Platform Onboarding, Governance (`AGENTS.md` / `GEMINI.md`), Unified QA Suite & MicroK8s Deployment (`hamradio`)

- **Date**: 2026-10-27
- **Status**: Completed (Branch: `feat/k8s-codewizard-onboarding`)
- **User Intent**: Transition `rmsgateway-next` from a standalone Docker container on `shack.localdomain` to a managed Kubernetes deployment in the MicroK8s `hamradio` namespace behind an HTTPS Ingress (`https://rms.microk8s.internal`), onboard the repository to the Code Wizard platform, establish mandatory AI coding agent instructions (`AGENTS.md` / `GEMINI.md`) and prompt history tracking (`AGENT_PROMPT_HISTORY.md`), and add standardized QA (`run_qa.sh`) and container build (`build_agent/build_containers.sh`) pipelines.
- **Key Decisions & Actions**:
  1. Ingested `rmsgateway-next` into Code Wizard (`codewizard_clone_repository`) and configured `.codewizard/gate.yaml` along with root scanner configurations (`.checkov.yaml`, `.gitleaks.toml`, `.hadolint.yaml`, `.markdownlint-cli2.jsonc`, `.semgrepignore`, `.shellcheckrc`, `.trivyignore`, `.yamllint.yaml`, `osv-scanner.toml`).
  2. Added `GET /healthz` endpoint to `WebApp` (`src/rmsgateway/web/app.py`) returning HTTP `200 OK` (`{"status": "ok", "version": ...}`) for Kubernetes `livenessProbe` and `readinessProbe`, with unit tests in `tests/test_web.py`.
  3. Remediated transitive CVEs in `requirements.txt`, `requirements-dev.txt`, and `pyproject.toml` (`aiohttp>=3.14.3`, `idna>=3.15`, `pip>=26.2.1`, `yamllint>=1.35.0`) and hardened `Dockerfile` with cluster Root CA (`certs/root_ca.crt`), internal APT/PyPI mirrors (`apt-cacher.microk8s.internal`, `nexus.internal`), and UID `10001` non-root execution.
  4. Created `run_qa.sh` (Ruff, Mypy, Yamllint, Pytest $\ge 80\%$ coverage gate, Bandit SAST) and `build_agent/build_containers.sh` targeting `nexus.microk8s.internal:7235/dk-docker/rmsgateway-next`.
  5. Created `k8s/deployment.yaml` (`ConfigMap`, `Deployment` with `replicas: 1` and `strategy: { type: Recreate }` to enforce single-consumer access to Direwolf KISS port `8011`, `Service`, and HTTPS `Ingress` at `rms.microk8s.internal`) and `k8s/secrets.yaml.example`.
  6. Authored `AGENTS.md`, `GEMINI.md`, `AGENT_PROMPT_HISTORY.md`, and `docs/code-wizard-onboarding.md`, and removed legacy root scratch files (`test_frame.py`, `test_cbits.py`, `redeploy.sh`).
- **Artifacts Created / Modified**:
  - `AGENTS.md`, `GEMINI.md`, `AGENT_PROMPT_HISTORY.md`
  - `docs/code-wizard-onboarding.md`, `docs/operations.md`, `README.md`, `CHANGELOG.md`
  - `src/rmsgateway/web/app.py`, `tests/test_web.py`
  - `Dockerfile`, `certs/root_ca.crt`, `requirements.txt`, `requirements-dev.txt`, `pyproject.toml`
  - `run_qa.sh`, `build_agent/build_containers.sh`
  - `k8s/deployment.yaml`, `k8s/secrets.yaml.example`
  - `.codewizard/gate.yaml`, `.checkov.yaml`, `.gitleaks.toml`, `.hadolint.yaml`, `.markdownlint-cli2.jsonc`, `.semgrepignore`, `.shellcheckrc`, `.trivyignore`, `.yamllint.yaml`, `osv-scanner.toml`

---

## Task #6: UI RF Beacon Toggle Checkbox & Gateway Control Panel Modal

- **Date**: 2026-10-28
- **Status**: Completed (Branch: `feat/ui-beacon-control-panel`)
- **User Intent**: Add a quick checkbox toggle in the `rmsgateway-next` web dashboard header to stop or start radio beacons immediately, and add a Control Panel modal popup (`<dialog>`) to adjust runtime settings including beacon interval, session-end beacon behavior, custom beacon message text, Winlink channel registration heartbeat interval, and station RF parameters, plus on-demand trigger buttons.
- **Key Decisions & Actions**:
  1. Upgraded `StationID` (`src/rmsgateway/station_id.py`) with runtime-configurable `enabled`, `interval_secs`, `beacon_on_session_end`, and `message` attributes, an `asyncio.Event` (`_wake_event`) so interval and enablement changes take effect immediately without waiting for the current sleep cycle, and `identify_now(..., force=True)` for on-demand manual beacon transmission even when periodic beacons are paused.
  2. Upgraded `ChannelReporter` (`src/rmsgateway/cms/channel.py`) with runtime-configurable `enabled` and `interval_secs`, `_wake_event` sleep interruption, and `report_now()` for immediate Winlink channel directory heartbeats.
  3. Made `GatewayConfig` (`src/rmsgateway/config.py`) mutable at runtime so station parameters (`frequency_hz`, `grid_square`, `power_watts`) updated via the Control Panel immediately propagate to subsequent Winlink CMS channel reports and the dashboard UI.
  4. Extended `WebApp` (`src/rmsgateway/web/app.py`) with `GET /api/settings`, `POST /api/settings` (with strict type and range validation), `POST /api/beacon/send`, and `POST /api/channel/report`, and wired `station_id` and `channel_reporter` in `Gateway.run()` (`src/rmsgateway/main.py`).
  5. Updated `_render_dashboard` in `src/rmsgateway/web/app.py` with a header `#beacon-enabled-toggle` checkbox + live status badge (`ON · 9m` / `STOPPED`), a `⚙️ Control Panel` button, a native HTML `<dialog id="control-panel-modal" closedby="any">` modal following modern web guidance (`showModal()`, `closedby="any"` with bounding-box light-dismiss fallback, and `overscroll-behavior: contain` on `dialog:modal` and `dialog::backdrop`), and live 5-second `/sessions` polling replacing the legacy 30-second full-page reload.
  6. Added unit tests in `tests/test_station_id.py`, `tests/test_channel.py`, and `tests/test_web.py` (285 tests passing, 89.92% total coverage).
- **Artifacts Created / Modified**:
  - `src/rmsgateway/station_id.py`, `src/rmsgateway/cms/channel.py`, `src/rmsgateway/config.py`, `src/rmsgateway/main.py`, `src/rmsgateway/web/app.py`
  - `tests/test_station_id.py`, `tests/test_channel.py`, `tests/test_web.py`
  - `AGENT_PROMPT_HISTORY.md`, `CHANGELOG.md`

---

## Task #7: OpenTelemetry, Pyroscope & Grafana Faro RUM Telemetry Onboarding

- **Date**: 2026-10-29
- **Status**: Completed (Branch: `feat/telemetry-onboarding`)
- **User Intent**: Complete full-stack observability onboarding for `rmsgateway-next` so Metrics, Logs, Traces, Continuous Profiles, and Frontend RUM telemetry flow into InfluxDB, Loki, Tempo, Pyroscope, and Grafana Faro.
- **Key Decisions & Actions**:
  1. Added `opentelemetry-api`, `opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-grpc`, `grpcio`, and `pyroscope-io` to `requirements.txt` and `pyproject.toml`.
  2. Created `src/rmsgateway/telemetry.py` configuring `pyroscope.configure(application_name="rmsgateway-next", server_address="http://pyroscope-ingest.microk8s.internal:4040")` and OpenTelemetry `TracerProvider` (`OTLPSpanExporter`), `MeterProvider` (`OTLPMetricExporter` + observable gateway gauges/counters), and `LoggerProvider` (`OTLPLogExporter` + root `LoggingHandler`) pointing to `http://otel.microk8s.internal:4317` with `service.name="rmsgateway-next"`.
  3. Added `create_otel_middleware()` in `WebApp` (`src/rmsgateway/web/app.py`) to trace HTTP requests while excluding `/health` and `/healthz` probe endpoints (`should_ignore_health_path`).
  4. Added `@grafana/faro-web-sdk` RUM initialization in `_render_dashboard()` (`src/rmsgateway/web/app.py`) pointing to `https://faro.microk8s.internal/collect` with `app.name: "rmsgateway-next-ui"`.
  5. Updated `rmsgateway-config` `ConfigMap` in `k8s/deployment.yaml` with `OTEL_EXPORTER_OTLP_ENDPOINT` and `PYROSCOPE_SERVER_ADDRESS`.
  6. Added unit tests in `tests/test_telemetry.py` and `tests/test_web.py`.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/telemetry.py`, `src/rmsgateway/main.py`, `src/rmsgateway/web/app.py`
  - `requirements.txt`, `pyproject.toml`, `k8s/deployment.yaml`
  - `tests/test_telemetry.py`, `tests/test_web.py`
  - `AGENT_PROMPT_HISTORY.md`, `CHANGELOG.md`

---

## Task #8: Consolidate AI Coding Agent Instructions & Standardize Code Wizard Pipeline

- **Date**: 2026-11-01
- **Status**: Completed (Branch: `docs/consolidate-agent-instructions`)
- **User Intent**: Consolidate duplicate agent instruction files across `grid-buster`, `aprs-web`, and `rmsgateway-next` into a single canonical `AGENTS.md` per repository under Antigravity's per-file (`24 KB`) and aggregate (`20,000-token`) rule budgets, enforce mandatory updates to `docs/`, `CHANGELOG.md`, and `AGENT_PROMPT_HISTORY.md`, and standardize the Code Wizard scanner ordering, pre-PR test build, and autonomous merge workflow.
- **Key Decisions & Actions**:
  1. Removed duplicate root `GEMINI.md` file (and the `AGENTS.md` / `GEMINI.md` byte-for-byte parity rule) so Antigravity loads `AGENTS.md` once (`~7.1 KB`) instead of consuming 2x token budget.
  2. Updated `AGENTS.md` with the standardized 7-step delivery pipeline, explicit pre-PR scanner execution order (`osv`, `multi_tool`, `checkov`, `bandit`, `semgrep`, `lint`, `testing`, and `build_containers(push=false)`), and autonomous PR merge policy once all gates and AI code review complete.
- **Artifacts Created / Modified**:
  - `AGENTS.md` (updated), `AGENT_PROMPT_HISTORY.md` (updated), `CHANGELOG.md` (updated)
  - `GEMINI.md` (removed)

---

## Task #9: Align `AGENTS.md` with CodeWizard Automated 3-Stage Webhook PR Pipeline

- **Date**: 2026-11-01
- **Status**: Completed (Branch: `docs/codewizard-webhook-pipeline`)
- **User Intent**: Stop manually queuing the 7 `codewizard_scan_*` MCP tools and `codewizard_build_containers` pre-PR (which duplicated work and bottlenecked Kafka queues), and update `AGENTS.md` and `docs/code-wizard-onboarding.md` to follow CodeWizard's automated 5-step / 3-stage Gitea PR webhook pipeline.
- **Key Decisions & Actions**:
  1. Replaced the legacy 7-step manual pre-PR scanner pipeline in `AGENTS.md` and `docs/code-wizard-onboarding.md` with the 5-step CodeWizard workflow: (1) Branch, local QA (`./run_qa.sh`), and docs, (2) Push, `codewizard_pull_repository`, and immediate PR creation, (3) Automated 3-stage PR webhook pipeline (Stage 1: `codewizard/code-review` first $\rightarrow$ Stage 2: 7-scanner gate `codewizard/scan-*` $\rightarrow$ Stage 3: branch test build `codewizard/container-build`), (4) Autonomous merge on AI approval + green pipeline (`do: "rebase-merge"`, `delete_branch_after_merge: true`), and (5) Post-merge production `main` container build monitoring and autonomous `kubectl rollout restart deployment/rmsgateway-next -n hamradio`.
- **Artifacts Created / Modified**:
  - `AGENTS.md`, `docs/code-wizard-onboarding.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`

---

## Task #10: Compact `AGENTS.md` Under Antigravity Multi-Workspace Rule Budget

- **Date**: 2026-11-08
- **Status**: In Progress (Branch: `docs/compact-agents-md`)
- **User Intent**: Reduce aggregate rule token usage across the 5 active hamradio workspaces (`20,841 / 20,000 tokens`, `104.2%`) so no workspace rule file is demoted.
- **Key Decisions & Actions**:
  1. Compacted `AGENTS.md` from `9,565` bytes (`3,189` tokens) to `7,465` bytes (`2,489` tokens, saving `700` tokens) while keeping all 5 CodeWizard PR pipeline stages and all AX.25/B2F/KISS/telemetry invariants intact.
- **Artifacts Created / Modified**:
  - `AGENTS.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`

---

## Task #11: Expand Domain OpenTelemetry Metrics, Custom RF/B2F/CMS Spans & W3C `traceparent` Propagation

- **Date**: 2026-11-21
- **Status**: Completed (Branch: `feat/observability-domain-telemetry`)
- **User Intent**: Bring `aprs-web` and `rmsgateway-next` up to date with all monitoring and observability standards across the hamradio portfolio.
- **Key Decisions & Actions**:
  1. Expanded `src/rmsgateway/telemetry.py` (`GATEWAY_GAUGE_SPECS`, `GATEWAY_COUNTER_SPECS`, `format_prometheus_metrics`) and `WebApp._metrics_snapshot()` to export 12 domain gauges and counters at 15s intervals (`rmsgateway_up`, `rmsgateway_uptime_seconds`, `rmsgateway_kiss_connected`, `rmsgateway_active_sessions`, `rmsgateway_total_sessions_total`, `rmsgateway_bytes_rf_to_cms_total`, `rmsgateway_bytes_cms_to_rf_total`, `rmsgateway_frames_rx_total`, `rmsgateway_frames_tx_total`, `rmsgateway_beacons_tx_total`, `rmsgateway_channel_reports_total`, `rmsgateway_channel_report_failures_total`).
  2. Added `trace_operation()` context manager and instrumented `ProxySession.run()` (`rmsgateway.b2f.session`), `StationID.identify_now()` (`rmsgateway.station_id.beacon`), and `ChannelReporter._report()` (`rmsgateway.cms.channel_report`).
  3. Updated `should_ignore_health_path()` to exclude `/metrics` and `/api/health` from HTTP trace spans and added W3C `traceparent` extraction (`propagate.extract`) in `create_otel_middleware()`.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/telemetry.py`, `src/rmsgateway/kiss/client.py`, `src/rmsgateway/station_id.py`, `src/rmsgateway/cms/channel.py`, `src/rmsgateway/proxy/session.py`, `src/rmsgateway/main.py`, `src/rmsgateway/web/app.py`
  - `tests/test_telemetry.py`, `docs/operations.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`

---

## Task #12: Add PAT + Mobilinkd RF Debug Harness (`pat-testing/`)

- **Date**: 2026-12-04
- **Status**: Completed (Branch: `feat/pat-testing-harness`)
- **User Intent**: Add a `pat-testing/` folder with configuration and tooling so this Linux workstation can call `K7NGS-5` over RF via an attached Mobilinkd Bluetooth KISS TNC using official upstream Pat, capture both sides of AX.25/B2F conversations, and inspect Pat/`wl2k-go` Go source code directly.
- **Key Decisions & Actions**:
  1. Confirmed host kernel `7.3.5-1-t2-noble` lacks `ax25` and `mkiss` modules (`AF_AX25` returns `EAFNOSUPPORT`) and Mobilinkd is a pure KISS TNC, so paired Pat's `ax25+agwpe` engine (`127.0.0.1:8000`) with `tncd` (`ben-kuhn/tncd`) as an independent userspace AX.25 v2.2 AGWPE-to-KISS bridge over `/dev/rfcomm0` (with a commented native BlueZ fallback).
  2. Created `pat-testing/setup.sh` to clone official upstream `la5nta/pat`, `la5nta/wl2k-go` (pinned to `pat/go.mod`), and `ben-kuhn/tncd` into git-ignored `pat-testing/src/` and compile `pat-testing/bin/pat` (`Pat v1.0.1`) and `pat-testing/bin/tncd` locally using Go 1.27.4.
  3. Created sanitized templates `pat-testing/config.json.example` (`mycall: K7NGS-10`, `locator: CN86rx`, `http_addr: 127.0.0.1:8085`, `connect_aliases.k7ngs-rf: ax25+agwpe:///K7NGS-5`, empty password placeholder) and `pat-testing/tncd.ini.example` (`callsign = K7NGS-10`, `device = /dev/rfcomm0`, `ota_baudrate = 1200`, `send_kiss_exit = false`).
  4. Created `pat-testing/run-tncd.sh` (validates config via `tncd check -c` and runs with `-vvv -tt --log-level debug`) and `pat-testing/run-pat-session.sh` (XDG-isolated Pat runner with `AGWPE_DEBUG=1`, synchronized `kubectl -n hamradio logs` streaming, and `/frames` + `/sessions` snapshots using `certs/root_ca.crt`).
  5. Updated `.gitignore` to keep local credentials, binaries, cloned upstream Go repos, mailbox state, and RF capture logs untracked, and updated `README.md`, `docs/operations.md`, `CHANGELOG.md`, and `AGENT_PROMPT_HISTORY.md`.
- **Artifacts Created / Modified**:
  - `pat-testing/README.md`, `pat-testing/config.json.example`, `pat-testing/tncd.ini.example`, `pat-testing/setup.sh`, `pat-testing/run-tncd.sh`, `pat-testing/run-pat-session.sh`
  - `.gitignore`, `README.md`, `docs/operations.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`

---

## Task #13: Fix AX.25 Session TX Drain, Unknown-Station `DM`, Re-`SABM` Race & Winlink B2F Protocol

- **Date**: 2026-12-05
- **Status**: Completed (Branch: `fix/ax25-b2f-handshake-and-drain`)
- **User Intent**: Fix the AX.25 and Winlink B2F bugs exposed by the first live dual-sided Pat + Mobilinkd + Direwolf RF capture (`20261205-053627`) and roll out the fix through the full CodeWizard PR and Kubernetes deployment pipeline.
- **Key Decisions & Actions**:
  1. Added event-driven TX wakeup (`_tx_event`), `drain()`, and drain-before-`DISC` semantics in `AX25Session.close(drain=True)` (`src/rmsgateway/ax25/session.py`) so queued final B2F responses (`FQ\r`) are never dropped before `DISC`.
  2. Added `build_dm_frame()` (`dest C=0, src C=1`, R-bits `0x60`, `_DM_F = 0x1F`) and updated `Gateway._on_frame()` (`src/rmsgateway/main.py`) to reply `DM (F=1)` to `SABME` and disconnected-station `DISC`/`I`/command-`S` frames while ignoring `UI`/`DM`/`UA`/response-`S` frames.
  3. Suppressed `session-end` Station ID beacons on sessions torn down by re-`SABM` (`suppress_end_id`) and guarded `self._sessions` cleanup by session object identity in `Gateway._run_session()`.
  4. Aligned `ProxySession` (`src/rmsgateway/proxy/session.py`) with `wl2k-go/fbb`: two's-complement proposal CRC `(-sum) & 0xFF`, proper client turn-taking (plain `FQ\r` after client `FF\r`, no `F>` suffix), `FS <+...>\r` proposal responses, `pause_t1()`/`resume_t1()` around `SOH`/`STX`/`EOT` binary message stream reading, and clean wait for client `DISC`.
  5. Pinned `opentelemetry-{api,sdk,exporter-otlp-proto-grpc}<1.46.0` in `requirements.txt` and `pyproject.toml` after detecting that `opentelemetry-sdk` `1.46.0` removed `opentelemetry.sdk._logs.LoggingHandler`.
  6. Added unit tests in `tests/test_ax25_session.py`, `tests/test_main.py`, and `tests/test_proxy.py` (`304 passed`, `90.39%` coverage) and updated `docs/ax25_state_machine.md`, `CHANGELOG.md`, and `AGENT_PROMPT_HISTORY.md`.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/ax25/session.py`, `src/rmsgateway/main.py`, `src/rmsgateway/proxy/session.py`
  - `requirements.txt`, `pyproject.toml`
  - `tests/test_ax25_session.py`, `tests/test_main.py`, `tests/test_proxy.py`
  - `docs/ax25_state_machine.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`


---

## Task #14: Fix `KissClient` EOF Reconnect Deadlock, Add AX.25 `PACLEN` Segmentation & Wire Transparent Winlink CMS Bridging

- **Date**: 2026-12-05
- **Status**: Completed (Branch: `feat/kiss-reconnect-and-cms-bridge`)
- **User Intent**: Fix the `KissClient` EOF reconnect deadlock observed when restarting Direwolf, and wire real transparent Winlink CMS (`cms.winlink.org:8772`) bridging in `ProxySession` so radio clients (Pat and WoAD) can send and receive real Winlink email through `K7NGS-5`.
- **Key Decisions & Actions**:
  1. Probed `cms.winlink.org:8772` directly and inspected `nwdigitalradio/rmsgw` and `la5nta/wl2k-go` to verify the exact live CMS Telnet handshake (`\rCallsign :\r` → `<client_base_callsign>\r` → `Password :\r` → `CMSTelnet\r` → `[WL2K-5.0-B2FWIHJM$]\r;PQ: <8-digits>\rCMS>\r`).
  2. Fixed `KissClient._connect_and_pump()` (`src/rmsgateway/kiss/client.py`) by replacing `asyncio.gather()` with `asyncio.wait(..., return_when=asyncio.FIRST_COMPLETED)` and cancelling the idle sibling task on EOF or socket error so `_connected.clear()` always runs and `run()` reconnects automatically with exponential backoff.
  3. Added `PACLEN = 128` I-frame payload segmentation in `AX25Session.send()` and drained remaining `_rx_queue` items on close in `AX25Session._aiter()` (`src/rmsgateway/ax25/session.py`).
  4. Upgraded `ProxySession` (`src/rmsgateway/proxy/session.py`) to open a TCP connection to `cms_host:cms_port`, complete the CMS Telnet login, coalesce the initial B2F greeting + `;PQ:` + `CMS>` into a single RF frame, and run transparent bidirectional byte pumps with 30ms CMS→RF coalescing, standalone `;;;;;;` keepalive filtering, half-duplex `pause_t1()`/`resume_t1()` around multi-frame client uploads after CMS `FS +`, 300s inactivity watchdog, and AX.25 TX drain before `DISC` on CMS EOF.
  5. Added regression unit tests and local TCP mock-CMS integration tests in `tests/test_kiss_client.py`, `tests/test_ax25_session.py`, and `tests/test_proxy.py` (`303 passed`, `91.51%` coverage) and updated `docs/architecture.md`, `docs/ax25_state_machine.md`, `CHANGELOG.md`, and `AGENT_PROMPT_HISTORY.md`.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/kiss/client.py`, `src/rmsgateway/ax25/session.py`, `src/rmsgateway/proxy/session.py`
  - `tests/test_kiss_client.py`, `tests/test_ax25_session.py`, `tests/test_proxy.py`
  - `docs/architecture.md`, `docs/ax25_state_machine.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`

---

## Task #15: Tune 1200-Baud AX.25 Window (`K = 3`), Air-Time-Compensated `T1`, Incoming `REJ` Retransmission & Duplicate I-Frame Handling

- **Date**: 2026-12-05
- **Status**: Completed (Branch: `fix/ax25-1200baud-window-and-rej`)
- **User Intent**: Fix the multi-kilobyte Winlink downlink stall exposed during the live 7.3 KB RF email transfer (`pat-testing/captures/20261205-065615/`) so large Winlink inbox messages download reliably over 1200-baud VHF packet.
- **Key Decisions & Actions**:
  1. Diagnosed from `20261205-065615` that `K = 7` queued ~8.5 s of continuous 1200-baud TX while `T1_SECS = 7.0` expired mid-burst, repeatedly re-queuing 7-frame bursts into Direwolf before the transmitter unkeyed to hear `K7NGS`'s `RR[4]` ACKs, and that incoming `REJ[5]` did not trigger immediate retransmission.
  2. Reduced `K` from `7` to `3` (`MAXFRAME = 3`) and added `_t1_timeout_secs()` (`T1_SECS + pending_bytes / T1_WIRE_BYTES_PER_SEC`) + ordered modulo-8 `_retransmit_pending()` in `src/rmsgateway/ax25/session.py`.
  3. Added incoming `REJ(N(R))` fast retransmission in `AX25Session._handle_supervisory()` and fixed `AX25Session._handle_information()` to process `N(R)` ACKs on duplicate/out-of-sequence I-frames and reply `RR(V(R))` to duplicates.
  4. Raised `CMS_COALESCE_SECS` from `0.03` to `0.15` in `src/rmsgateway/proxy/session.py` so adjacent CMS `FC` + `F>` lines pack into a single AX.25 I-frame.
  5. Added regression unit tests in `tests/test_ax25_session.py` and updated `docs/ax25_state_machine.md`, `docs/architecture.md`, `CHANGELOG.md`, and `AGENT_PROMPT_HISTORY.md`.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/ax25/session.py`, `src/rmsgateway/proxy/session.py`
  - `tests/test_ax25_session.py`
  - `docs/ax25_state_machine.md`, `docs/architecture.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`

---

## Task #16: Calibrate Live RF Audio / Direwolf Timings, Add Mobilinkd TNC3 RX Meter CLI & Update Operations Docs

- **Date**: 2026-12-05
- **Status**: Completed (Branch: `docs/rf-tuning-and-tnc3-meter`)
- **User Intent**: Diagnose remaining downlink frame loss during live 18 KB Winlink email transfers, calibrate Mobilinkd TNC3 RX audio directly over `/dev/rfcomm0` without a phone companion app, verify zero-retry RF operation, and record all findings and tooling in docs and changelog.
- **Key Decisions & Actions**:
  1. Tuned `direwolf.localdomain` (`/etc/direwolf/direwolf-rmsgateway.conf`) to `DWAIT 50` (500 ms) and `TXDELAY 50` (500 ms) with SignaLink USB `card 4` `PCM 100%` (`alsactl store`) and verified `KissClient` auto-reconnected in 1 s on `direwolf-rmsgateway.service` restart without restarting the K8s pod.
  2. Built stdlib-only `pat-testing/monitor-tnc3.py` using Mobilinkd's KISS extended hardware command (`0x06`) protocol (`GET_ALL_VALUES`, `STREAM_VOLUME`, `SET_INPUT_GAIN`, `ADJUST_INPUT_LEVELS`, `SAVE_EEPROM_SETTINGS`) to measure live RX input levels over `/dev/rfcomm0`.
  3. Identified HT Battery Save ON + maxed HT volume + TNC3 `input_gain = 2` clipping the TNC3 ADC at `254/255`; disabled HT Battery Save, lowered HT volume, set TNC3 `input_gain = 0` saved to EEPROM (`66–69%`, `raw = 38–46` on live `K7NGS-5` beacons), and verified a 100% first-try **12.2 s / 0-retry** live Winlink CMS RF session (`pat exit=0`) plus full 18 KB real Winlink inbox delivery.
  4. Updated `pat-testing/README.md`, `docs/operations.md`, `CHANGELOG.md`, and `AGENT_PROMPT_HISTORY.md`.
- **Artifacts Created / Modified**:
  - `pat-testing/monitor-tnc3.py`, `pat-testing/README.md`, `docs/operations.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`

---

## Task #17: Harden AX.25 Frame Parsing & Gateway TaskGroup Error Propagation (Issues #7, #8)

- **Date**: 2026-12-08
- **Status**: Completed (Branch: `fix/error-handling-hardening`)
- **User Intent**: Audit all open Gitea issues in `dan/rmsgateway-next` and execute the approved remediation plan (deferring Issue #6 until cluster-wide authentication is viable). PR 1 fixes application-level error handling for Issues #7 and #8.
- **Key Decisions & Actions**:
  1. Replaced silent bare `except Exception:` in `_parse_frame()` (`src/rmsgateway/ax25/session.py`) with explicit `IndexError`/`ValueError`/`TypeError` warnings (including length and hex preview) and `ERROR` traceback logging for unexpected parser faults, plus a truncated-digipeater check (`not is_last or offset >= len(data)`) and `log_errors=False` option for `FrameLog._parse()`.
  2. Replaced silent `contextlib.suppress(Exception)` in `FrameLog.record()` (`src/rmsgateway/frame_log.py`) with debug logging.
  3. Hardened `Gateway.run()`, `Gateway._run_session()`, `Gateway._on_frame_sync()`, and `_async_main()` (`src/rmsgateway/main.py`) to log fatal `TaskGroup` exceptions with full tracebacks, track frame-dispatch tasks with done-callback exception logging, race `gateway_task` against `stop_event.wait()` via `asyncio.wait(..., return_when=FIRST_COMPLETED)`, always run `gateway.stop()` + `shutdown_telemetry()` in `finally`, and re-raise fatal errors instead of hanging until SIGTERM.
  4. Added unit tests in `tests/test_ax25_session.py`, `tests/test_frame_log.py`, and `tests/test_main.py`, and updated `docs/architecture.md`, `CHANGELOG.md`, and `AGENT_PROMPT_HISTORY.md`.
- **Artifacts Created / Modified**:
  - `src/rmsgateway/ax25/session.py`, `src/rmsgateway/frame_log.py`, `src/rmsgateway/main.py`
  - `tests/test_ax25_session.py`, `tests/test_frame_log.py`, `tests/test_main.py`
  - `docs/architecture.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`

---

## Task #18: Container Supply Chain, Build TLS Policy & Kubernetes `NetworkPolicy` Hardening (Issues #9, #11, #12, #13)

- **Date**: 2026-12-08
- **Status**: Completed (Branch: `fix/container-and-k8s-hardening`)
- **User Intent**: Execute PR 2 of the approved Gitea issue remediation plan covering container build context hygiene (#13), base image digest pinning (#11), registry TLS verification handling (#9), and cluster-accurate Kubernetes `NetworkPolicy` isolation (#12), while leaving Issue #6 deferred until cluster-wide authentication is viable.
- **Key Decisions & Actions**:
  1. Created `.dockerignore` (and removed the accidental `.dockerignore` line from `.gitignore` so it is tracked in Git) excluding `.git/`, `.env`, `.venv/`, `pat-testing/`, `tests/`, `docs/`, `k8s/`, `build_agent/`, and scanner configs while explicitly retaining `certs/root_ca.crt`, `requirements.txt`, and `src/` (Issue #13).
  2. Pinned both `Dockerfile` `FROM python:3.12-slim` stages to the verified Nexus-cached Python `3.12.16` OCI index digest `@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016` (Issue #11).
  3. Removed hardcoded `--tls-verify=false` from `build_agent/build_containers.sh` (`podman login` and `podman push`), allowing Podman to enforce TLS by default while honoring `container-builder`'s `/etc/containers/registries.conf.d/10-nexus-mirrors.conf` for HTTP-only `nexus.microk8s.internal:7235`, and added `REGISTRY_TLS_VERIFY`/`REGISTRY_CERT_DIR` overrides plus `set -u`-safe array expansion (Issue #9).
  4. Added `NetworkPolicy/rmsgateway-next-network-policy` in `k8s/deployment.yaml` matching verified live MicroK8s cluster labels/VIPs (`ingress/nginx-ingress-microk8s`, `house/otel-collector`, `house/pyroscope`, CoreDNS/Pi-hole, LAN Direwolf `192.168.0.0/23:8011`, and public internet Winlink CMS/API ports) and removed the `CKV2_K8S_6` skip in `.checkov.yaml` (Issue #12).
  5. Updated `README.md`, `docs/operations.md`, `CHANGELOG.md`, and `AGENT_PROMPT_HISTORY.md`.
- **Artifacts Created / Modified**:
  - `.dockerignore` (created)
  - `Dockerfile`, `build_agent/build_containers.sh`, `k8s/deployment.yaml`, `.checkov.yaml`
  - `README.md`, `docs/operations.md`, `CHANGELOG.md`, `AGENT_PROMPT_HISTORY.md`
