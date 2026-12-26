# `SutureAI-CN/platform` — L2 Repo Manifest

> **Parent Standards**: Always read **L0** [`SutureAI-CN/.github/AGENTS.md`](https://github.com/SutureAI-CN/.github/blob/main/AGENTS.md) first; load L1 docs (`git-and-pr-workflow.md`, `architecture-and-registries.md`, `dual-env-and-docker.md`) only when relevant.
> **How to Extend**: Read [`docs/extension-playbook.md`](./docs/extension-playbook.md) before adding a provider, API router, demo recording, or contract change.
> **Team Focus & Human Newcomers**: Human newcomers focus on project walkthroughs, literature/product research, black-box testing/verification, and filing reproducible Issues + concise briefings per [`SutureAI-CN/.github/CONTRIBUTING.md`](https://github.com/SutureAI-CN/.github/blob/main/CONTRIBUTING.md) (no core coding required). Core code changes in this repository are executed by the Lead Maintainer + AI Agents consuming those verified Issues.

## Repo Boundaries & Runtime Contract

- **Unified Container Entrypoint**: Port `8000` (Nginx serves Vite SPA and reverse-proxies `/api/` to `backend:8000`).
- **Frontend ↔ Backend Boundary**: `src/` talks to `server/` strictly via `/api/*` HTTP endpoints; never share runtime imports across `src/` and `server/`.
- **Cross-Repo Scoring Boundary**: External scoring integrates strictly via `ScoringProvider` (`HttpScoringProvider`) and `schemaVersion: 1` contract (`server/app/providers/scoring_contract.py`); never import `suture_scoring`.
- **Persistence & Health**: SQLite DB + uploads live under `/app/data` (`SUTURE_DATA_DIR=/app/data`). Keep `GET /api/health` unauthenticated and side-effect-free.
- **No Local PR Template**: Intentionally inherits `SutureAI-CN/.github/PULL_REQUEST_TEMPLATE.md`.

## Verification Commands

- **Pre-PR Ecosystem Gate (WSL / Linux)**:
  ```bash
  python3 ../.github/tools/eco_doctor.py check --repo . --base-ref origin/main --markdown
  ```
- **Backend Offline Tests**:
  - Windows PowerShell: `server\.venv\Scripts\python.exe -m pytest server\tests`
  - WSL (using Windows venv without clobbering `.venv`):
    ```bash
    cd server && ./.venv/Scripts/python.exe -m pytest --basetemp='F:\ws-dev\systems\ar-suture-ai\.tmp\pytest-platform' < /dev/null
    ```
- **Frontend Build**: `npm run build` (from WSL: `cmd.exe /c "call npm run build" < /dev/null`)
- **Docker Config Check**: `docker compose config -q` (from WSL: `cmd.exe /c "docker compose config -q" < /dev/null`)

## Hygiene Guardrails

- Ephemeral test/agent scratch belongs in `.tmp/` and must be removed before commit.
- Never commit `.env`, `data/` runtime DBs/videos, `.claude/`, or LaTeX `build/` artifacts.
