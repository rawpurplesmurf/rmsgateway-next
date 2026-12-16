# RMS Gateway Next — AI Coding Agent Instructions

You are working on the **RMS Gateway Next** (`rmsgateway-next`) Winlink RMS VHF/UHF packet gateway codebase (Python `asyncio` service bridging Direwolf KISS TNC over TCP `8011` to Winlink CMS using connected-mode AX.25 v2.2 and the Winlink B2F protocol, with an `aiohttp` status dashboard, Prometheus metrics, OpenTelemetry + Pyroscope + Grafana Faro RUM, deployed to the MicroK8s `hamradio` namespace). Follow these guidelines for every change you introduce.

## Mandatory 5-Step CodeWizard PR & Deployment Pipeline

Always use an isolated `feat/*`, `fix/*`, or `docs/*` branch and Pull Request workflow. **NEVER commit or push directly to `main`**, and **NEVER manually queue the 7 `codewizard_scan_*` MCP tools or `codewizard_build_containers` before opening a Pull Request** (CodeWizard orchestrates review, scanning, and container builds automatically via Gitea PR webhooks in sequential stages).

```text
[1. Branch, Local QA & Docs] ──> [2. Push, Sync Worktree & Open PR] ──> [3. Automated 3-Stage PR Pipeline] ──> [4. Autonomous Rebase-Merge] ──> [5. Main Container Build & K8s Rollout]
```

### 1. Branch, Local Dev Verification & Documentation Maintenance
1. Sync `main` and create an isolated branch: `git checkout main && git pull origin main && git checkout -b feat/<name>` (or `fix/<name>`, `docs/<name>`).
2. Run `./run_qa.sh` (`ruff check`, `mypy src/`, `yamllint`, `pytest --cov=rmsgateway --cov-fail-under=80`, `bandit -r src/`) and ensure 100% pass before committing.
3. Update documentation before committing:
   - **`README.md` & `docs/`**: Keep `docs/architecture.md`, `docs/ax25_state_machine.md`, `docs/configuration.md`, `docs/operations.md`, and `README.md` accurate.
   - **`CHANGELOG.md`**: Record user-visible changes under `[Unreleased]` ([Keep a Changelog](https://keepachangelog.com/)).
   - **`AGENT_PROMPT_HISTORY.md`**: Append `## Task #<N>: <Title>` recording `Date`, `Status`, `User Intent`, `Key Decisions & Actions`, and `Artifacts Created / Modified`.
   - **Single Rule File & Transparency Standard**: Maintain `AGENTS.md` as the sole canonical agent instruction file in this repository (do not recreate `GEMINI.md`) and show full diagnostic output without piping/hiding.
4. Do **NOT** dispatch `codewizard_scan_*` or `codewizard_build_containers` manually before opening a PR.

### 2. Push, Sync Worktree & Open the PR Immediately
1. Commit and push to Gitea (`git@gitea.microk8s.internal:dan/rmsgateway-next.git`): `git add -A && git commit -m "<type>(<scope>): <message>" && git push -u origin <branch-name>`.
2. Sync the CodeWizard worktree: `codewizard_pull_repository(repo_name="rmsgateway-next", branch="<branch-name>")`.
3. Immediately open the Pull Request targeting `main` via `codewizard_open_pull_request` or `gitea_repoCreatePullRequest` with detailed notes.

### 3. Follow CodeWizard's Automated 3-Stage PR Pipeline
- **Stage 1 — AI Code Review (`codewizard/code-review`)**: `codewizard-reviewer` (`qwen3.6:35b`) runs **first**. Monitor with `codewizard_get_pr_status`, `codewizard_get_pull_request_review`, or `codewizard_get_pr_comments`. If `REQUEST_CHANGES` or blocking findings occur, scanners are skipped; fix locally, run `./run_qa.sh`, commit, push, and `codewizard_pull_repository` until `APPROVED`.
- **Stage 2 — 7-Scanner Gate (`codewizard/scan-*`)**: After `APPROVED`, CodeWizard runs `osv-scanner`, `multi-tool`, `checkov`, `bandit`, `semgrep`, `lint`, and `testing`. If any fails, inspect `codewizard_get_job_report`, fix, push, and `codewizard_pull_repository`.
- **Stage 3 — Branch Container Build (`codewizard/container-build`)**: Runs `container-builder` (`push=false`), turning `codewizard/pipeline` green (`success`).

### 4. Autonomous Merge on AI Approval + Green Pipeline
- Once `codewizard/code-review` is `APPROVED` and `codewizard/pipeline` is `success`, merge without waiting for human approval via `gitea_repoMergePullRequest` (`do: "rebase-merge"`, `delete_branch_after_merge: true`).

### 5. Post-Merge Production Build & Autonomous Kubernetes Rollout
- Merging to `main` triggers the production `container-builder` job (`push=true`, pushing `nexus.microk8s.internal:7235/dk-docker/rmsgateway-next:latest`). Monitor via `codewizard_get_job_status` / `codewizard_get_job_log` until `status: "completed"` (do not queue manual builds).
- **Authorized Autonomous Kubernetes Rollout**: Apply manifest updates if modified (`kubectl apply -f k8s/deployment.yaml`), run `kubectl rollout restart deployment/rmsgateway-next -n hamradio`, and verify `kubectl rollout status deployment/rmsgateway-next -n hamradio` plus `/healthz`, `/metrics`, and `https://rms.microk8s.internal`.

---

## Architecture, Operational Reference & Technical Guardrails

| Item | Value |
| :--- | :--- |
| **Git remote** | `git@gitea.microk8s.internal:dan/rmsgateway-next.git` |
| **Container image** | `nexus.microk8s.internal:7235/dk-docker/rmsgateway-next:latest` (`build_agent/build_containers.sh`) |
| **K8s deployment** | `deployment/rmsgateway-next` in namespace `hamradio` (`k8s/deployment.yaml`, `replicas: 1`, `Recreate`) |
| **Ingress & TLS** | `https://rms.microk8s.internal` (`ingressClassName: public`, `step-issuer`) |
| **Config & Secrets** | `ConfigMap/rmsgateway-config`; `Secret/rmsgateway-secrets` (`CMS_PASSWORD`, `CMS_API_KEY`) |
| **Direwolf KISS TCP** | `direwolf.localdomain:8011` (`K7NGS-5` on `144.930 MHz`) |

### Key Technical Invariants
- **Single-Consumer KISS Constraint (`replicas: 1`, `Recreate`)**: Only ONE gateway instance may connect to `direwolf.localdomain:8011` at any time. Multiple simultaneous KISS consumers respond to incoming `SABM` frames with duplicate `UA` responses on RF. Never scale above `replicas: 1` or switch to `RollingUpdate`.
- **AX.25 v2.2 C-Bit & R-Bits Compliance (`src/rmsgateway/ax25/session.py`)**:
  - Outbound Command frames (`I`, `SABM`, `DISC`) MUST set `dest C=1, src C=0`.
  - Outbound Response frames (`UA`, `DM`, `RR`, `RNR`, `REJ`) MUST set `dest C=0, src C=1`.
  - Reserved SSID bits (`0x60`) MUST always be set (`11`), and I-frames MUST include `PID = 0xF0` (No Layer 3).
- **Half-Duplex 1200-Baud ARQ Timers (`src/rmsgateway/ax25/session.py`, `src/rmsgateway/proxy/session.py`)**:
  - Maintain `T1_SECS = 7.0`, `T2 = 0.5s` delayed ACK coalescing, and immediate `REJ` on out-of-sequence I-frames.
  - During multi-frame B2F message uploads (`FS +`), `ProxySession` MUST call `ax25.pause_t1()` while reading the uplink stream and `ax25.resume_t1()` afterward so gateway retransmissions do not collide with the transmitting client.
- **`FrameLog.__bool__` & `EventLog.__bool__` Invariant**: Both log classes wrap a `collections.deque` that is empty at startup. Their `__bool__` method MUST always return `True` so `if self.event_log:` / `if self.frame_log:` guards never evaluate as `False` when empty.
- **Observability & Health Probe Exclusion (`src/rmsgateway/telemetry.py`, `src/rmsgateway/web/app.py`)**: Keep `/health` and `/healthz` excluded from OpenTelemetry HTTP spans (`should_ignore_health_path`) and maintain Grafana Faro RUM (`app.name: "rmsgateway-next-ui"`).
- **Dependency Security Pins**: Maintain `aiohttp>=3.14.3`, `idna>=3.15` (`CVE-2026-45409`), and `pip>=26.2.1` (`CVE-2025-8869`, `CVE-2026-1703`, `CVE-2026-3219`, `CVE-2026-6357`, `CVE-2026-8643`, `CVE-2026-13346`) across `requirements.txt`, `requirements-dev.txt`, and `pyproject.toml`.
