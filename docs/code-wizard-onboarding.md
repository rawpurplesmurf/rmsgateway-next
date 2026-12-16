# Code Wizard CI Scanners & PR Governance

## Overview

The `rmsgateway-next` repository is governed by the automated **Code Wizard** review, security scanning, and container build platform.

To maintain code security, reliability, and RF protocol compliance across the `hamradio` Kubernetes namespace, all changes must pass Code Wizard PR gates prior to merging into `main`.

---

## 1. Scanner Suite

When a Pull Request is opened or updated, Code Wizard automatically dispatches the following specialized scanners configured in `.codewizard/gate.yaml`:

| Scanner Check | Tool | Scope |
| :--- | :--- | :--- |
| `codewizard/scan-lint` | Ruff / Yamllint / ShellCheck / Hadolint / Markdownlint | Python styling, YAML manifests, shell scripts, Dockerfile, and docs |
| `codewizard/scan-bandit` | Bandit SAST | Python static security vulnerabilities |
| `codewizard/scan-semgrep` | Semgrep | Polyglot OWASP Top 10 & application security rules |
| `codewizard/scan-osv` | OSV Scanner | Open Source Vulnerability SCA scanner against `requirements*.txt` |
| `codewizard/scan-checkov` | Checkov | Kubernetes (`k8s/deployment.yaml`) and `Dockerfile` IaC security |
| `codewizard/scan-multi-tool` | Gitleaks / Trivy / Audit | Consolidated secret leak and dependency audit |
| `codewizard/code-review` | AI Code Reviewer | Automated diff analysis and architectural validation |

---

## 2. Mandatory 5-Step Synchronization & PR Workflow

CodeWizard orchestrates the entire review, scanning, and container build lifecycle automatically via Gitea PR webhooks in 3 sequential stages (`codewizard/code-review` $\rightarrow$ `codewizard/scan-*` $\rightarrow$ `codewizard/container-build`). **Do NOT manually queue the 7 `codewizard_scan_*` MCP tools or `codewizard_build_containers` before opening a Pull Request.**

1. **Run Local QA Suite**:
   ```bash
   ./run_qa.sh
   ```
2. **Push Feature Branch & Synchronize Code Wizard Worktree**:
   ```bash
   git push -u origin <branch-name>
   ```
   ```python
   codewizard_pull_repository(repo_name="rmsgateway-next", branch="<branch-name>")
   ```
3. **Open Pull Request Immediately**:
   Call `codewizard_open_pull_request(repo_name="rmsgateway-next", title="...", head="<branch-name>", base="main", body="...")` with copious notes.
4. **Follow CodeWizard's 3-Stage Automated Pipeline & Autonomous Merge**:
   - **Stage 1 (`codewizard/code-review`)**: `codewizard-reviewer` (`qwen3.6:35b`) runs first. If changes are requested, fix locally, push, and `codewizard_pull_repository`.
   - **Stage 2 (`codewizard/scan-*`)**: Dispatched automatically once AI review approves.
   - **Stage 3 (`codewizard/container-build`)**: Branch test build (`push=false`) triggered automatically once Stage 1 & Stage 2 pass.
   - **Autonomous Merge**: Once `codewizard/code-review` is `APPROVED` and `codewizard/pipeline` is `success`, merge via `gitea_repoMergePullRequest` (`do="rebase-merge"`, `delete_branch_after_merge=True`).
5. **Post-Merge Production Build & Autonomous K8s Rollout**:
   Merging to `main` triggers the production `container-builder` job (`push=true` $\rightarrow$ `nexus.microk8s.internal:7235/dk-docker/rmsgateway-next:latest`). Monitor via `codewizard_get_job_status`, then execute `kubectl rollout restart deployment/rmsgateway-next -n hamradio && kubectl rollout status deployment/rmsgateway-next -n hamradio`.
