# `SutureAI-CN/platform` — L2 Extension Playbook

> **When to load**: Only when adding or modifying providers, FastAPI routers, demo recordings, or `ScoringResult` v1 contract fields in `platform`.
> Follow the **Unified Registry Standard** in `SutureAI-CN/.github/docs/agents/architecture-and-registries.md`.

---

## 1. Adding a New `ScoringProvider` or `ReportProvider`

1. Implement a class satisfying `ScoringProvider` or `ReportProvider` in `server/app/providers/<name>.py` (defined in `server/app/providers/base.py`).
2. Register a `Settings`-driven factory in `server/app/providers/__init__.py` via `default_scoring_registry.register(...)` or `default_report_registry.register(...)` with explicit `description` and `required_settings`.
3. If new `SUTURE_*` env vars are introduced, add them to `server/app/config.py`, root `.env.example`, and `server/.env.example`.
4. Add 100% offline unit tests (using `httpx.MockTransport` or in-memory stubs) under `server/tests/` — never add hardcoded `if/elif` branches in `services/pipeline.py`.

---

## 2. Adding a New Backend API Domain Router

1. Create `server/app/routers/<domain>.py` exporting `router = APIRouter(prefix="/api/<domain>", tags=["<domain>"])`.
2. Register it in `server/app/routers/registry.py` (`build_default_router_registry()`) with a concise `description`. Do not edit `server/app/main.py` directly.
3. Add FastAPI `TestClient` tests in `server/tests/` verifying auth, status codes, and `app.state.mounted_routers`.

---

## 3. Registering a New Demo Recording

1. Place the hand-annotated v1 JSON under `server/demo/<id>.json` (keep raw `.mp4` videos out of Git in umbrella `media/`).
2. Register its filename and SHA-256 hash in `server/demo/registry.json` (or run `python -m app.demo register <video> --id <id>` from `server/`).
3. Verify `python3 ../.github/tools/eco_doctor.py check --repo .` passes the `registries` check.

---

## 4. Evolving the `ScoringResult` v1 Contract

Follow the Cross-Repo Contract Evolution SOP in `SutureAI-CN/.github/docs/agents/architecture-and-registries.md`:
1. Update `code/.github/contracts/scoring-result.v1.golden.json` first.
2. Sync `server/app/providers/scoring_contract.py` (`SCORING_RESULT_V1_JSON_SCHEMA` **and** `validate_scoring_result_v1`).
3. If dimension keys or scoring stages change, sync `server/app/providers/dimensions.py`, `server/app/providers/base.py`, and `src/api/sessionStatus.js` together.
4. Run `eco_doctor.py check --umbrella ..` and `pytest` to confirm zero cross-repo drift.
