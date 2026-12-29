# PHASE 33 – VERCEL `FUNCTION_INVOCATION_FAILED` INVESTIGATION & RECOVERY REPORT

**Project:** Smart Multipurpose Emergency Drone Delivery and Route Optimization System (DroneDispatch)  
**Deployed URL:** [https://drone-iota-cyan.vercel.app/](https://drone-iota-cyan.vercel.app/)  
**Repository:** [https://github.com/sahiti006-hub/Drone.git](https://github.com/sahiti006-hub/Drone.git) (`main` at commit `5768939`)  
**Report Date:** December 27, 2026  
**Live Deployment Status:** **NOT YET FIXED** (live URL still returns `500 FUNCTION_INVOCATION_FAILED` pending Vercel environment variable configuration, commit/push, and redeploy)  
**Pre-Deployment Audit:** **Phase 33.1 Completed (Local — Uncommitted, Not Deployed)**  
**Local Automated Test Results:** **204 passed, 1 skipped in 35.73s** (0 failed; `test_postgres_production_app_boot` skipped because `psycopg_binary` wheel download timed out from `files.pythonhosted.org`)  

---

## 1. Access & Evidence Limitations

* **Vercel runtime logs:** This environment has no `VERCEL_TOKEN` and no installed/authenticated Vercel CLI (`%APPDATA%\com.vercel.cli\Data` contains only `config.json` and telemetry files; no `auth.json`). Therefore, the exact live Vercel serverless traceback could **not** be pulled directly from Vercel's API.
* **What WAS verified directly:**
  1. Live HTTP responses from `https://drone-iota-cyan.vercel.app/` (`/` , `/login`, `/api/health`, `/static/css/style.css`).
  2. Exact git diff between the last working Phase 31 deployment (`2d55492`) and Phase 32 (`5768939`).
  3. Complete inspection of `vercel.json`, `api/index.py`, `wsgi.py`, `app/__init__.py`, `app/config.py`, `app/routes/health.py`, `app/routes/auth.py`, `app/extensions.py`, `app/services/auth_service.py`, and `requirements.txt`.
  4. Third-party import scan of every module under `app/`.
  5. Subprocess cold-start import simulations of `api.index` under multiple production environment configurations.

> **Action to confirm exact live traceback:** Open Vercel Dashboard → Project `drone` → **Deployments** → latest deployment → **Functions / Logs** tab and verify the `ValueError` or `ModuleNotFoundError` printed on cold start.

---

## 2. Live Probe Evidence (Before Fix)

Direct HTTPS probes executed against `https://drone-iota-cyan.vercel.app/` on December 27, 2026 returned identical errors across every route — including static assets rewritten through `vercel.json`:

| Path | HTTP Status | `X-Vercel-Error` | `Content-Length` | `X-Vercel-Id` |
| :--- | :---: | :--- | :---: | :--- |
| `GET /` | `500` | `FUNCTION_INVOCATION_FAILED` | `96` | `bom1::wfthk-1798391591632-7bb1548ec6b9` |
| `GET /login` | `500` | `FUNCTION_INVOCATION_FAILED` | `96` | `bom1::hf77b-1798391593048-ee710355befc` |
| `GET /api/health` | `500` | `FUNCTION_INVOCATION_FAILED` | `96` | `bom1::8t22p-1798391571405-a268d7da001f` |
| `GET /static/css/style.css` | `500` | `FUNCTION_INVOCATION_FAILED` | `96` | `bom1::kxkmx-1798391594436-219f5ce88f63` |

Because `vercel.json` rewrites `/(.*)` to `/api/index.py?__route=/$1`, a failure during **module import** of `api/index.py` takes down every single path before Flask handles any request.

---

## 3. Root Cause Analysis

### 3.1 Primary Cause: Phase 32 Fail-Closed Validation Halting Import on Missing/Invalid Vercel Env Vars
* On **Phase 31 commit `2d55492`**, `https://drone-iota-cyan.vercel.app/` successfully booted Flask:
  * `GET /login` → `200 OK`
  * `GET /login?next=/dashboard` → `200 OK`
  * `GET /static/css/style.css` → `200 OK`
  * `GET /api/health` → `503` returning `"host": "127.0.0.1"`, `"database_name": "smart_emergency_drone_db"`, `"error": "(pymysql.err.OperationalError) (2003, \"Can't connect to MySQL server on '127.0.0.1' ([Errno 111] Connection refused)\")"`.
  * That live response proved **no external `DATABASE_URL` or `DB_HOST` was configured in Vercel's production environment** at that time.
* In **Phase 32 commit `5768939`**, `app/__init__.py` began explicitly calling `validate_production_environment(config_class)` inside `create_app("production")`. (Previously, `ProductionConfig.__init__` was never invoked because `flask_app.config.from_object(config_class)` receives the class object, not an instance.)
* Because `wsgi.py` executes `app = create_app(env_name)` (defaulting to `"production"`) at **module import time**, missing/weak `SECRET_KEY` and/or missing `DATABASE_URL` (or `DB_HOST`/`DB_USER`/`DB_PASSWORD`/`DB_NAME`) raises an unhandled `ValueError` during cold start of `api/index.py` → Vercel returns **`500 FUNCTION_INVOCATION_FAILED`**.
* **Reproduced locally** with `VERCEL=1` and unset env vars (exact traceback matches `api/index.py:19` → `wsgi.py:33` → `app/__init__.py:86` → `app/config.py:195`).
* **Phase 32 protections were intentionally preserved** — startup validation was NOT disabled or bypassed.

### 3.2 Secondary Real Deployment Bugs Found & Fixed

1. **Missing PostgreSQL driver in `requirements.txt` (`ModuleNotFoundError: No module named 'psycopg'`):**
   * `app/config.py` explicitly advertises and normalizes `postgres://` → `postgresql://` for Supabase/Neon/PostgreSQL.
   * With `SQLAlchemy>=2.0.0` (resolved to `2.1.6` in `.venv`), SQLAlchemy's default dialect driver for `postgresql://` is **`psycopg`** (v3), NOT `psycopg2`.
   * Neither `psycopg` nor `psycopg2-binary` was listed in `requirements.txt`.
   * **Reproduced locally:** Setting `DATABASE_URL=postgres://...` crashed `api/index.py` at import time inside `db.init_app(flask_app)` with `ModuleNotFoundError: No module named 'psycopg'`.
2. **`FLASK_ENV` default mismatch between `wsgi.py` and `app/config.py`:**
   * `wsgi.py` defaulted `FLASK_ENV` to `"production"`, while `resolve_database_uri()` in `app/config.py` defaulted `FLASK_ENV` to `"development"`.
   * When `VERCEL=1` and `FLASK_ENV` was unset, `resolve_database_uri()` evaluated at import time under `"development"`, falling back to `sqlite:///instance/drone_system.db` (or `127.0.0.1:3306`) and causing a misleading `"Accidental SQLite database detected in production"` error during validation.
3. **Stale import-time config values in `create_app("production")`:**
   * `Config.SQLALCHEMY_DATABASE_URI`, `SQLALCHEMY_ENGINE_OPTIONS`, and `SECRET_KEY` were only evaluated when `app.config` was first imported rather than refreshed from the active environment inside `create_app("production")`.
4. **Overbroad substring check for `localhost`/`127.0.0.1`:**
   * `validate_production_environment()` checked `"127.0.0.1" in db_uri or "localhost" in db_uri`, which could falsely reject remote URLs whose database name or password contained `"localhost"`. It now parses the actual hostname via `urllib.parse.urlparse(db_uri).hostname` and checks `("127.0.0.1", "localhost", "::1")`.

### 3.3 Additional Operational Note Verified
* Third-party imports across `app/` are strictly: `dotenv`, `flask`, `flask_migrate`, `flask_sqlalchemy`, `flask_wtf`, `numpy`, `pandas`, `sqlalchemy`, `werkzeug` — all present in `requirements.txt`.
* `PyMySQL 1.2.3` handles `ssl_verify_cert=true` properly (maps `"true"` to `ssl.CERT_REQUIRED`). Note: `ssl-mode=REQUIRED` (Aiven's raw URI query style) is **not** a recognized PyMySQL keyword argument; use `ssl_verify_cert=true` or remove `ssl-mode=REQUIRED` when configuring a `mysql+pymysql://` URL.
* `VercelServerlessMiddleware` + `api/index.py` + `wsgi.py` + `vercel.json` were verified across `/`, `/login`, `/login?next=/dashboard`, `/api/health`, `/static/css/style.css`, `/debug-vercel` (404), and `/api/debug-vercel` (404).

---

## 4. Files Changed

| File | Change |
| :--- | :--- |
| `app/config.py` | Default `env` in `resolve_database_uri()` to `"production"` when `VERCEL=1`; reject **all** `sqlite://` / `sqlite+` URLs unconditionally on `VERCEL=1` (even if `ALLOW_SQLITE_IN_PRODUCTION=1`) and in non-Vercel production unless explicitly overridden; parse database hostname via `urllib.parse.urlparse` (with `try/except ValueError`) to reject `127.0.0.1`, `localhost`, `::1`, and `0.0.0.0` without leaking raw URLs or credentials. |
| `app/__init__.py` | In `create_app("production")`, after `validate_production_environment()` passes, refresh `SQLALCHEMY_DATABASE_URI`, `SQLALCHEMY_ENGINE_OPTIONS`, and `SECRET_KEY` from the active environment. |
| `requirements.txt` | Added `psycopg[binary]>=3.1.0` so `postgres://` / `postgresql://` deployments do not crash at import time with `ModuleNotFoundError: No module named 'psycopg'`. |
| `tests/test_security_and_audit.py` | Updated `test_production_environment_validation_accepts_valid_configuration` line 264 from `sqlite:///instance/prod_demo.db` to a valid remote MySQL URI (`mysql+pymysql://drone_user:example-pass@db.example.com:3306/dronedb`) so it validates true production config instead of relying on SQLite. |
| `tests/test_vercel_and_auth_hardening.py` | Added 9 regression tests covering `VERCEL=1` default env behavior, hostname-parsed loopback rejection (`localhost`, `127.0.0.1`, `[::1]`, `0.0.0.0`), explicit SQLite rejection in production and unconditionally on Vercel, no secret/DB URL leakage in errors, valid remote MySQL boot, fail-closed rejection on missing env vars, PostgreSQL URL normalization/validation, and PostgreSQL full boot (`importorskip("psycopg")`). |

**Security protections preserved:**
* `validate_production_environment()` remains enforced in production.
* No hardcoded passwords, secrets, or fallback `SECRET_KEY`.
* No SQLite fallback in production (`ALLOW_SQLITE_IN_PRODUCTION` remains opt-in only).
* `/debug-vercel` and `/api/debug-vercel` remain removed (404).
* No destructive database operations or UI/app redesign.

---

## 5. Verification & Test Results

### 5.1 Cold-Start Entry-Point Simulations (`api.index`)
* `VERCEL=1`, `FLASK_ENV` unset, no `SECRET_KEY` / `DATABASE_URL` → Fails closed with clean, non-misleading `ValueError` (no bogus `"Accidental SQLite"` line).
* `VERCEL=1`, `FLASK_ENV=production`, strong 64-char `SECRET_KEY`, remote `mysql://` `DATABASE_URL` → Imports cleanly; `/login` → `200`, `/` (JSON) → `200`, `/static/css/style.css` → `200`, `/api/health` → `503` (expected with unreachable placeholder host).
* `VERCEL=1`, `FLASK_ENV=testing`, `VercelServerlessMiddleware` matrix → `/api/index.py?__route=/` (`Accept: text/html`) → `302 /login`; `Accept: application/json` → `200`; `/login` → `200`; `/login&next=%2Fdashboard` → `200`; `/api/health` → `200`; `/static/css/style.css` → `200`; `/debug-vercel` & `/api/debug-vercel` → `404`.
* Note: `psycopg[binary]` was added to `requirements.txt` and has **not** yet been installed in the local Windows `.venv` (no live Postgres instance required locally).

### 5.2 14-Case Production Entry-Point Matrix (`import api.index`)

Executed in clean isolated subprocesses against the actual Vercel entry point `api/index.py`:

| Scenario | Result | Observed Output |
| :--- | :---: | :--- |
| Valid MySQL (`mysql://` + `ssl_verify_cert=true`) | **PASS** | `BOOT_OK` → normalized to `mysql+pymysql://...` |
| Valid MySQL (`mysql+pymysql://` + `ssl_verify_cert=true`) | **PASS** | `BOOT_OK` → `mysql+pymysql://...` |
| Valid MySQL (`DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PASSWORD`, `DB_NAME`) | **PASS** | `BOOT_OK` → `mysql+pymysql://...@db.remote.example.com:3306/dronedb?charset=utf8mb4` |
| Valid Postgres (`postgres://` + `sslmode=require`) | **UNVERIFIED LOCALLY** | `BOOT_FAIL` → `ModuleNotFoundError: No module named 'psycopg'` (`psycopg[binary]` added to `requirements.txt`, not installed in local `.venv`) |
| Valid Postgres (`postgresql+psycopg://` + `sslmode=require`) | **UNVERIFIED LOCALLY** | `BOOT_FAIL` → `ModuleNotFoundError: No module named 'psycopg'` (same reason as above) |
| Missing `SECRET_KEY` | **PASS** | `BOOT_FAIL` → `ValueError` (`SECRET_KEY is missing or set to an insecure placeholder`) |
| Short `SECRET_KEY` (< 32 chars) | **PASS** | `BOOT_FAIL` → `ValueError` (`SECRET_KEY must be at least 32 characters long`) |
| Placeholder `SECRET_KEY` (`dev-secret-key-change-in-production`) | **PASS** | `BOOT_FAIL` → `ValueError` (`SECRET_KEY is missing or set to an insecure placeholder`) |
| Missing `DATABASE_URL` (`VERCEL=1`, `FLASK_ENV` unset) | **PASS** | `BOOT_FAIL` → `ValueError` (`Database configuration incomplete`, no bogus SQLite message) |
| Missing `DATABASE_URL` (`VERCEL=1`, `FLASK_ENV=production`) | **PASS** | `BOOT_FAIL` → `ValueError` (`Database configuration incomplete`) |
| Localhost MySQL (`127.0.0.1`) on `VERCEL=1` | **PASS** | `BOOT_FAIL` → `ValueError` (`DATABASE_URL points to localhost/127.0.0.1`) |
| IPv6 loopback (`[::1]`) on `VERCEL=1` | **PASS** | `BOOT_FAIL` → `ValueError` (`DATABASE_URL points to localhost/127.0.0.1`) |
| Explicit `DATABASE_URL=sqlite:///...` (non-Vercel prod) | **PASS (Phase 33.1)** | `BOOT_FAIL` → `ValueError` (`Accidental SQLite database detected in production`) |
| Explicit `DATABASE_URL=sqlite:///...` on `VERCEL=1` + `ALLOW_SQLITE_IN_PRODUCTION=1` | **PASS (Phase 33.1)** | `BOOT_FAIL` → `ValueError` (`SQLite database URLs are prohibited on Vercel serverless deployments`) |
| Explicit `DATABASE_URL=sqlite:///:memory:` on `VERCEL=1` | **PASS (Phase 33.1)** | `BOOT_FAIL` → `ValueError` (`SQLite database URLs are prohibited on Vercel serverless deployments`) |
| Loopback `0.0.0.0` MySQL on `VERCEL=1` | **PASS (Phase 33.1)** | `BOOT_FAIL` → `ValueError` (`DATABASE_URL points to localhost/127.0.0.1`) |
| Remote MySQL DB name containing `'localhost'` | **PASS** | `BOOT_OK` (no false positive after switching to `urlparse().hostname`) |

### 5.3 Security, Secrets & Destructive-DDL Scan

* **Phase 33.1 modified/untracked files:** `app/__init__.py`, `app/config.py`, `requirements.txt`, `tests/test_security_and_audit.py`, `tests/test_vercel_and_auth_hardening.py`, and untracked `docs/final_submission/PHASE_33_VERCEL_FUNCTION_RECOVERY_REPORT.md`.
* **Tracked sensitive files:** Zero `.env`, `.db`, `.sqlite`, `.pem`, `.key`, or credentials files tracked in git.
* **Secrets scan:** Zero real credentials, tokens, database URLs, or passwords found. Configuration validation errors verified **not** to leak `SECRET_KEY`, DB passwords, or raw `DATABASE_URL`.
* **Destructive DDL / auto-migration scan:** Zero `db.create_all()`, `db.drop_all()`, `stamp()`, or `upgrade()` calls anywhere in `app/`, `api/index.py`, `wsgi.py`, or `scripts/seed_production_users.py` (only a comment at `scripts/seed_production_users.py:82`).
* **Local `psycopg[binary]` install attempt:** Retried twice (`pip install "psycopg[binary]>=3.1.0"` with 15s and 60s timeouts); both timed out downloading `psycopg_binary-3.3.11-cp314-cp314-win_amd64.whl` (3.0 MB) from `files.pythonhosted.org`, so full PostgreSQL `create_app("production")` boot remains unverified locally (URL normalization, config validation, and pooling options are verified unconditionally).

### 5.4 Complete Automated Test Suite (`pytest`)
```text
collected 205 items
======================= 204 passed, 1 skipped in 35.73s =======================
```
* **Skipped (1):** `tests/test_vercel_and_auth_hardening.py::test_postgres_production_app_boot` (`psycopg[binary] could not be installed in local .venv (PyPI download timeout)`).
* **Deleted / weakened:** 0. (`test_production_environment_validation_accepts_valid_configuration` was updated to use a remote MySQL URI so SQLite is no longer accepted as valid production config.)

---

## 6. Vercel Pre-Deployment Checklist & Recovery Steps

Changes are currently **local and uncommitted** — no commit, push, Vercel deployment, or remote database modification was performed.

### Checklist Before Deploying
- [ ] Confirm the exact cold-start traceback in **Vercel Dashboard → Project `drone` → Deployments → Logs/Functions** (to rule out any Vercel-side build/env issue not visible locally).
- [ ] Set **Environment Variables** in **Vercel → Settings → Environment Variables** (scope: **Production**):
  - [ ] `FLASK_ENV` = `production`
  - [ ] `SECRET_KEY` = cryptographically random ≥ 32-char string (`python -c "import secrets; print(secrets.token_hex(32))"`)
  - [ ] `DATABASE_URL` = externally hosted persistent database URL (NOT `localhost`, NOT `127.0.0.1`, NOT `sqlite://`):
    - **MySQL (TiDB Cloud / Railway / Aiven):** `mysql+pymysql://<USER>:<PASSWORD>@<HOST>:<PORT>/<DB_NAME>?ssl_verify_cert=true` *(avoid `ssl-mode=REQUIRED` — unsupported by PyMySQL)*
    - **PostgreSQL (Supabase / Neon / Vercel Postgres):** `postgresql+psycopg://<USER>:<PASSWORD>@<HOST>:<PORT>/<DB_NAME>?sslmode=require` *(explicit `+psycopg` works across both SQLAlchemy 2.0 and 2.1)*
  - [ ] Do **not** set `ALLOW_SQLITE_IN_PRODUCTION=1` in Vercel.
- [ ] Apply Alembic migrations against the hosted DB (from your local machine; never automatic on Vercel):
  ```powershell
  $env:DATABASE_URL = "<YOUR_HOSTED_DATABASE_URL>"
  $env:FLASK_ENV = "production"
  $env:SECRET_KEY = "<YOUR_PRODUCTION_SECRET_KEY>"
  flask db current
  flask db upgrade
  flask db current   # expect: 7c3f198b42e0 (head)
  ```
- [ ] *(Optional — idempotent)* Provision initial role accounts with strong `>=12`-char passwords:
  ```powershell
  $env:ADMIN_INITIAL_PASSWORD = "<STRONG_PASSWORD>"
  $env:OPERATOR_INITIAL_PASSWORD = "<STRONG_PASSWORD>"
  $env:REQUESTER_INITIAL_PASSWORD = "<STRONG_PASSWORD>"
  python scripts/seed_production_users.py
  ```
- [ ] Commit & push the Phase 33 changes to `origin/main` (or trigger a **Redeploy** in Vercel after saving env vars).
- [ ] *(If using PostgreSQL)* Verify in the Vercel build log that `psycopg[binary]` installed cleanly and `import api.index` succeeded.
- [ ] Verify the live deployment after redeploy:
  - [ ] `GET /api/health` → `200` (minimal status only, no DB internals leaked)
  - [ ] `GET /login` → `200`
  - [ ] `GET /login?next=/dashboard` → `200` (preserves hidden `next` input)
  - [ ] `GET /static/css/style.css` → `200`
  - [ ] `GET /debug-vercel` and `GET /api/debug-vercel` → `404`
  - [ ] Valid login → redirects to role dashboard; invalid login → `401` flash error; logout works.
