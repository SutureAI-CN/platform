# Repository Agent Guidelines (`SutureAI-CN/platform`)

This repository follows the organization-wide engineering standard in
[SutureAI-CN/.github `AGENTS.md`](https://github.com/SutureAI-CN/.github/blob/main/AGENTS.md).
Whenever org and repo instructions overlap, follow the stricter rule.

## Non-Negotiable Rules

1. **Plain Chinese PR / approval header first**:
   - The top of every Pull Request description and every approval request MUST begin with a handwritten, plain-language Chinese section titled `## 变更摘要（中文）` explaining what changed, why, the exact scope, and how it was verified.
   - This repository intentionally omits a local `.github/pull_request_template.md` so it inherits `SutureAI-CN/.github/PULL_REQUEST_TEMPLATE.md` as the single source of truth.
2. **Strict docs-vs-code separation**:
   - Documentation changes (`docs/**`, `README.md`, `QUICKSTART.md`, `*.md`, `*.tex`) MUST live on standalone `docs/<topic>` branches and PRs.
   - Never mix documentation edits into feature/fix/chore code PRs (and vice versa).
3. **Architecture & decoupling**:
   - Frontend (`src/`) communicates with the backend (`server/`) strictly through the `/api/*` HTTP boundary so the client and backend can be split cleanly into separate repositories later. Do not share runtime code across `src/` and `server/`.
   - Scoring integrations go strictly through the `ScoringProvider` HTTP contract (`docs/video-scoring-api.md`), never by directly importing modules from the `scoring` repository.
4. **Docker-first runtime**:
   - The default unified entrypoint is port `8000` (the frontend Nginx container serves the built SPA and reverse-proxies `/api/` to `backend:8000`).
   - Backend persistent state (SQLite DB and uploaded videos) is stored at `/app/data` (`SUTURE_DATA_DIR=/app/data`, bind-mounted from `./data`).
   - Keep `GET /api/health` unauthenticated and side-effect-free for container healthchecks.

## Verification & Local Commands

Run these before committing or opening a PR:

- **Docker full stack (default)**: `docker compose up --build` (validate config with `docker compose config -q`)
- **Frontend build**: `npm run build`
- **Backend tests (Windows PowerShell)**: `server\.venv\Scripts\pytest.exe` (or run `pytest` from `server/`)
- **Local dev (optional non-Docker)**: `npm start`

## Hygiene

- Put ephemeral agent/test artifacts in `.tmp/` and remove them before committing.
- Never commit `.env`, `data/` runtime files, or large media (`*.mp4`, `*.mov`, `*.webm`, `*.mkv`).
