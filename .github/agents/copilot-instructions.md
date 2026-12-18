SPDX-FileCopyrightText: 2026 Andrew Grimberg
SPDX-License-Identifier: Apache-2.0

# captive-portal Development Guidelines

Auto-generated from all feature plans. Last updated: 2026-04-14

## Active Technologies
- Python 3.12+ (runtime: Python 3.13 from HA base image) + FastAPI, Uvicorn, SQLModel, Pydantic, Jinja2, Argon2-cffi, HTTPX, passlib (003-addon-structure-refactor)
- SQLite via SQLModel (unchanged by this feature) (003-addon-structure-refactor)
- Python 3.12+ (type-annotated, mypy-enforced) + FastAPI, Uvicorn, SQLModel, Pydantic, Jinja2, s6-overlay (from HA base image) (004-dual-port-networking)
- SQLite via SQLModel ORM (`/data/captive_portal.db`) (004-dual-port-networking)
- Python 3.12+ (strict mypy, full type annotations) + FastAPI, Jinja2, SQLModel (SQLAlchemy + Pydantic), python-multipart (005-admin-ui-pages)
- SQLite via SQLModel ORM (existing `persistence/database.py` engine) (005-admin-ui-pages)
- Python 3.12+ (strict mypy, full type annotations) + FastAPI 0.100+, Jinja2, SQLModel (SQLAlchemy + Pydantic), HTTPX (async HTTP client for HA REST API), python-multipart (006-integrations-auto-detect)
- Python 3.12+ + FastAPI, httpx, SQLModel, Pydantic, uvicorn, passlib, argon2-cffi (008-omada-controller-wiring)
- SQLite via SQLModel (ORM), path: `/data/captive_portal.db` (008-omada-controller-wiring)
- Python 3.12+ with strict mypy type checking + FastAPI, SQLModel, SQLAlchemy, Pydantic, Jinja2, Uvicorn, httpx (011-voucher-purge)
- SQLite (via SQLModel/SQLAlchemy); lightweight schema migrations in `database.py` (011-voucher-purge)
- Python 3.12+ with full type annotation coverage (mypy strict) + FastAPI 0.115+, SQLModel, Jinja2, Pydantic v2, cryptography (Fernet), httpx (012-yaml-to-webui-config)
- SQLite via SQLModel/SQLAlchemy (file: `/data/captive_portal.db`) (012-yaml-to-webui-config)

- Python 3.12+ (per `pyproject.toml` `requires-python = ">=3.12"`) + FastAPI, uvicorn\[standard\], SQLModel, Jinja2, pydantic, argon2-cffi, httpx, passlib, python-multipart, email-validator (002-addon-app-wiring)

## Project Structure

```text
addon/src/
src/
tests/
```

## Commands

```bash
uv sync --project addon --all-extras
uv run --project addon pytest tests/ --cov=captive_portal \
  --cov-config=addon/pyproject.toml
uv run --project addon ruff check addon/src tests
uv run --project addon pre-commit run mypy -a
```

## Code Style

Python 3.15 (per `addon/pyproject.toml` `requires-python = ">=3.15,<3.16"`): Follow standard conventions

## Recent Changes
- 012-yaml-to-webui-config: Added Python 3.12+ with full type annotation coverage (mypy strict) + FastAPI 0.115+, SQLModel, Jinja2, Pydantic v2, cryptography (Fernet), httpx
- 011-voucher-purge: Added Python 3.12+ with strict mypy type checking + FastAPI, SQLModel, SQLAlchemy, Pydantic, Jinja2, Uvicorn, httpx
- 008-omada-controller-wiring: Added Python 3.12+ + FastAPI, httpx, SQLModel, Pydantic, uvicorn, passlib, argon2-cffi


<!-- MANUAL ADDITIONS START -->
<!-- MANUAL ADDITIONS END -->
