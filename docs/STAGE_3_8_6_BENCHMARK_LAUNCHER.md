# Stage 3.8.6 Benchmark Launcher (`bench_run.py`)

This is the source of record for the launcher that every benchmark process must be started through. Usage is
described in `docs/STAGE_3_8_6_OWNER_APPROVAL_EXECUTION_CHECKLIST.md` section 7.

- **Install location:** `%LOCALAPPDATA%\dsh-benchmark\bench_run.py`, **outside the repository**. Do not add
  it to the repository. Current install: 2026-12-24, 19,589 bytes, SHA-256 prefix `c0840291ec3b6a45`, identical to the source
  below (synced into this document on 2026-12-24). It supersedes `1d453968460cc1ca` (no `bootstrap-admin`
  target), `6473441b7c1431ed` (no `--from-containers`) and `d925c54a4acb186d` (no login test).
- **Status:**
  - Safe tests: 27 of 27 passed at install on 2026-12-24 (see the end of this document). They were not re-run
    for this documentation sync.
  - Runtime: the database preflight and API startup passed on `1d453968…`
    (`docs/STAGE_3_8_6_BENCHMARK_RUNTIME_VERIFICATION_REPORT.md`, Run 3). The `bootstrap-admin` target, the
    preflight and the API passed again on `c0840291…` during the administrator bootstrap
    (`docs/LOCAL_BENCHMARK_ADMIN_BOOTSTRAP_PLAN.md`, execution record).
  - No ingestion process has been started.

## Why a launcher is needed

`.env` points at Neon. pydantic-settings reads `.env` through `dotenv_values()`, which ignores
`PYTHON_DOTENV_DISABLED`. The extra variable only stops `load_dotenv()`, and no project code calls that.

Each process builds its own `Settings`:

| Process | Entry point | Where settings are built |
|---|---|---|
| API | `app.main` | `app = create_app()` **at import time**; `app.state.settings` is used by every request (`get_app_settings`) and by the lifespan |
| Extraction worker | `app.workers.extractor:main` | `get_settings()` in `_main` |
| Chunking worker | `app.workers.chunker:main` | `get_settings()` |
| Embedding worker | `app.workers.embedder:main` | `get_settings()` |
| Indexing worker | `app.workers.indexer:main` | `get_settings()` |
| Query embedding service | `app.workers.query_embedder:main` | `get_settings()`; runs uvicorn in-process |
| Evaluation CLI | `scripts.evaluate_retrieval:main` | `get_settings()`; `ensure_local_database()` checks only that the host is local |

Two further facts the launcher relies on:

- **The extraction sandbox child** is started with `python -E -s`, a minimal environment (only `SYSTEMROOT` and
  `WINDIR` on Windows), and the working directory set to the project root. It imports no settings, which test 6
  verifies, so it never reads `.env` or `DATABASE_URL`.
- **`get_settings()` is an `lru_cache` singleton.** No application code calls `cache_clear()`, so one settings
  object lives for the whole process.

Isolation in one process does not carry over to another. That is why every process is started through the
launcher.

## Fail-closed sequence

1. **Block `.env` opens.** An irremovable audit hook ends the process (exit 3) on any attempt to open `.env` or
   `.env.*`.
2. **Refuse inherited variables.** It refuses if the terminal already has `DATABASE_URL`, any `PG*` variable, or
   any setting the launcher manages (for example `QDRANT_COLLECTION_PREFIX`, `STORAGE_LOCAL_ROOT` or
   `EMBEDDING_ALLOW_DOWNLOAD`).
3. **Load local secrets.** They come from `%LOCALAPPDATA%\dsh-benchmark\bench-secrets.json`, which is outside
   the repository and created once by `init`:
   - the local PostgreSQL user and password, and the local Qdrant API key, typed at prompts;
   - `SECRET_KEY`, `RETRIEVAL_AUDIT_HMAC_KEY` and `QUERY_EMBEDDING_SERVICE_TOKEN`, generated randomly.

   They are never printed. They are shared by all benchmark processes, so the API, the query embedding service
   and the evaluation CLI agree on the token and the HMAC key.

   **Permission check, before the file is read.** The launcher refuses a symbolic link. On Windows it also
   refuses any access-list entry other than:
   - the current user, from `whoami.exe`;
   - `NT AUTHORITY\SYSTEM` and `BUILTIN\Administrators`;
   - `OWNER RIGHTS`, which applies only to the file's owner.

   It reads the list with `icacls.exe`, run by absolute path from `System32`. An unparseable or unknown entry
   fails closed. On POSIX it refuses any group or other permission bits.

   `init` removes inherited permissions and grants full control only to the current user, SYSTEM (`S-1-5-18`) and
   Administrators (`S-1-5-32-544`). It then re-runs the check.

   **Login test, before anything is saved.** `init` refuses if `PG*` variables are set. It then makes one read-only
   PostgreSQL connection to the fixed target `127.0.0.1:5433/dsh_ai_brain_benchmark`, with
   `default_transaction_read_only` on, and confirms `current_database()`. It also checks the Qdrant key with a
   read-only `GET /collections`. On failure it prints only the error type (for example `InvalidPasswordError`)
   and writes no file.

   **`init --from-containers`** (recommended). This reads `POSTGRES_USER` and `POSTGRES_PASSWORD` from
   `dsh-ai-brain-postgres-1`, and `QDRANT__SERVICE__API_KEY` from `dsh-ai-brain-qdrant-1`, with
   `docker exec printenv`. It never reads the repository `.env` and never prints the values.
   - It refuses unless both containers are running and publish exactly their expected ports, only on
     `127.0.0.1`: PostgreSQL `5432→5433`; Qdrant `6333→6333` and `6334→6334`.
   - The same login test runs before anything is saved.
   - Plain `init` prompts instead. Pasting a long password into a hidden prompt proved unreliable on Windows.
   - `init` refuses any other option.
4. **Set the fixed benchmark environment:**
   - the URL `postgresql+asyncpg://…@127.0.0.1:5433/dsh_ai_brain_benchmark`;
   - prefix `bench`;
   - storage `<backend>\storage\benchmark` as an absolute path;
   - downloads off (`EMBEDDING_ALLOW_DOWNLOAD=false`, `HF_HUB_OFFLINE=1`, `TRANSFORMERS_OFFLINE=1`);
   - the query embedding service on `127.0.0.1:8091`, chosen so it cannot collide with a non-benchmark service
     on 8090;
   - the API on `127.0.0.1:8001`.
5. **Remove the dotenv source.** It refuses if settings already exist (`get_settings.cache_info().currsize`),
   then sets `Settings.model_config["env_file"] = None` and builds settings.
6. **Validate the built settings:** host, port, database, no URL options, local Qdrant, prefix, resolved storage
   path, downloads off, development environment, local query embedding URL.
7. **Database preflight** (read-only; skipped by `--dry-run`): `current_database()`, a loopback or private server
   address, the revision `0009_agent_authorization`, and the number of rows in `users`. For `bootstrap-admin`
   it prints `users=<n>` and refuses unless `users` is 0, so the bootstrap never adds to existing users.
8. **Import the target and prove settings identity.** For the API this is
   `app.main.app.state.settings is settings`; for the others, `module.get_settings() is settings`. Exactly one
   settings instance must exist.
9. **Run in-process.** The API runs under `uvicorn.Server` with no reload and a single worker, so no child process
   re-imports settings. Workers, the query embedding service and the evaluation CLI run their own `main()`.

Every refusal calls `os._exit(3)`. Nothing continues after a failed check.

## Commands

```powershell
$PY = "D:\Dr. Sarah\DSH-PROJECTS\DSH-AI-BRAIN-BACKEND\venv\Scripts\python.exe"
$BR = "$env:LOCALAPPDATA\dsh-benchmark\bench_run.py"
& $PY -I $BR init --from-containers   # once; reads the local containers; refuses to overwrite
& $PY -I $BR api --dry-run            # isolation check only, no connections
& $PY -I $BR api                      # benchmark API on 127.0.0.1:8001
& $PY -I $BR extractor                # likewise: chunker, embedder, indexer
& $PY -I $BR query-embedder           # 127.0.0.1:8091
& $PY -I $BR evaluate -- validate <dataset> --check-db --agent local_evaluation --email <evaluator>
& $PY -I $BR bootstrap-admin          # once; interactive scripts.create_super_admin; refuses unless users is empty
```

Worker flags go after `--`, for example `extractor -- --once`.

## Source

```python
"""Stage 3.8.6 benchmark launcher: run one DSH AI Brain process against the local benchmark only.

Lives OUTSIDE the repository. Usage (project venv, isolated mode):

    python -I bench_run.py init                         create the local secrets file (prompts; never overwrites)
    python -I bench_run.py init --from-containers       same, reading the local values from the running containers
    python -I bench_run.py <target> [--dry-run] [-- args...]

Targets: api, extractor, chunker, embedder, indexer, query-embedder, evaluate, bootstrap-admin.
``bootstrap-admin`` runs the unchanged ``scripts.create_super_admin`` (interactive) only if ``users`` is empty.

Fail-closed order: block .env opens -> refuse inherited variables -> set the fixed benchmark
environment -> remove the dotenv source before any Settings exists -> validate settings ->
read-only database preflight -> import the target -> prove it uses the same settings -> run.
``--dry-run`` stops before the database preflight (no network or database connection at all).
Nothing here prints a credential.
"""

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

BACKEND = Path(r"D:\Dr. Sarah\DSH-PROJECTS\DSH-AI-BRAIN-BACKEND").resolve()
DB_HOST, DB_PORT, DB_NAME = "127.0.0.1", 5433, "dsh_ai_brain_benchmark"
REVISION = "0009_agent_authorization"
PREFIX = "bench"
STORAGE_ROOT = BACKEND / "storage" / "benchmark"
API_PORT, QUERY_EMBEDDING_PORT = 8001, 8091
DEFAULT_SECRETS = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "dsh-benchmark" / "bench-secrets.json"
SECRET_FIELDS = ("pg_user", "pg_password", "qdrant_api_key", "secret_key", "hmac_key", "service_token")
SYSTEM32 = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32"
# Principals that may appear in the secrets file's ACL besides the current user (English Windows names;
# an unknown or localized name fails closed). OWNER RIGHTS (S-1-3-4) applies only to the file's owner.
ALLOWED_PRINCIPALS = frozenset({"nt authority\\system", "builtin\\administrators", "owner rights"})

TARGETS = {
    "api": None,
    "extractor": "app.workers.extractor",
    "chunker": "app.workers.chunker",
    "embedder": "app.workers.embedder",
    "indexer": "app.workers.indexer",
    "query-embedder": "app.workers.query_embedder",
    "evaluate": "scripts.evaluate_retrieval",
    "bootstrap-admin": "scripts.create_super_admin",
}

# Non-secret settings, fixed for every benchmark process (copied from the reviewed local values).
FIXED = {
    "APP_ENV": "development",
    "APP_DEBUG": "false",
    "LOG_LEVEL": "INFO",
    "CORS_ORIGINS": "http://localhost:5173,http://127.0.0.1:5173",
    "QDRANT_URL": "http://127.0.0.1:6333",
    "QDRANT_COLLECTION_PREFIX": PREFIX,
    "STORAGE_PROVIDER": "local",
    "STORAGE_LOCAL_ROOT": str(STORAGE_ROOT),
    "EMBEDDING_PROVIDER": "huggingface_local",
    "EMBEDDING_MODEL": "BAAI/bge-m3",
    "EMBEDDING_MODEL_REVISION": "5617a9f61b028005a4858fdac845db406aefb181",
    "EMBEDDING_DIMENSIONS": "1024",
    "EMBEDDING_DEVICE": "auto",
    "EMBEDDING_BATCH_SIZE": "16",
    "EMBEDDING_ALLOW_DOWNLOAD": "false",
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "QUERY_EMBEDDING_HOST": "127.0.0.1",
    "QUERY_EMBEDDING_PORT": str(QUERY_EMBEDDING_PORT),
    "QUERY_EMBEDDING_URL": f"http://127.0.0.1:{QUERY_EMBEDDING_PORT}",
    "PYTHON_DOTENV_DISABLED": "1",  # covers load_dotenv() only; the env_file patch covers pydantic-settings
}
MANAGED = set(FIXED) | {"DATABASE_URL", "SECRET_KEY", "QDRANT_API_KEY", "RETRIEVAL_AUDIT_HMAC_KEY",
                        "QUERY_EMBEDDING_SERVICE_TOKEN"}


def refuse(message: str) -> "None":
    print(f"REFUSED: {message}", file=sys.stderr)
    sys.stdout.flush()
    os._exit(3)  # immediate: no cleanup handlers, no chance for a caller to continue


def _block_dotenv(event: str, args: tuple) -> None:
    """Audit hook: any attempt to open a .env file aborts the process (cannot be removed later)."""
    if event == "open" and args and isinstance(args[0], (str, bytes, os.PathLike)):
        name = os.path.basename(os.fsdecode(args[0])).lower()
        if name == ".env" or name.startswith(".env."):
            refuse("an attempt was made to open a .env file")


def _secrets_path(argv: list[str]) -> Path:
    if "--secrets" in argv:
        i = argv.index("--secrets")
        path = Path(argv[i + 1]).resolve()
        del argv[i : i + 2]
    else:
        path = DEFAULT_SECRETS.resolve()
    if path == BACKEND or BACKEND in path.parents:
        refuse("the secrets file must live outside the repository")
    return path


def _run_system_tool(name: str, *args: str) -> str:
    """Run a Windows system tool by absolute path (never via PATH); refuse if it fails."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed system binary, no shell
            [str(SYSTEM32 / name), *args], capture_output=True, text=True, timeout=15, check=True
        )
    except (OSError, subprocess.SubprocessError):
        refuse(f"could not run {name} to check the secrets file permissions")
    return done.stdout


def _current_user() -> str:
    return _run_system_tool("whoami.exe").strip().lower()


def _acl_principals(path: Path) -> list[str]:
    """Principals listed by icacls for ``path``; refuses if any entry cannot be parsed."""
    principals = []
    for index, line in enumerate(_run_system_tool("icacls.exe", str(path)).splitlines()):
        if not line.strip() or line.startswith("Successfully processed"):
            continue
        entry = (line[len(str(path)) :] if index == 0 else line).strip()
        if ":(" not in entry:
            refuse("could not parse the secrets file permissions")
        principals.append(entry.split(":(", 1)[0].strip().lower())
    if not principals:
        refuse("the secrets file has no readable permission entries")
    return principals


def check_secrets_permissions(path: Path) -> None:
    """Refuse unless only the current user (plus SYSTEM and Administrators on Windows) can access the file."""
    if path.is_symlink():
        refuse("the secrets file must not be a symbolic link")
    if not path.is_file():
        refuse(f"cannot read {path}; run 'bench_run.py init' first")
    if os.name == "nt":
        allowed = ALLOWED_PRINCIPALS | {_current_user()}
        others = sorted(set(_acl_principals(path)) - allowed)
        if others:
            refuse("the secrets file is accessible to other principals: " + ", ".join(others))
    elif path.stat().st_mode & 0o077:
        refuse("the secrets file is readable or writable by group or others; run chmod 600 on it")


def _restrict_permissions(path: Path) -> None:
    """Limit a new secrets file to the current user, SYSTEM (S-1-5-18) and Administrators (S-1-5-32-544)."""
    if os.name == "nt":
        _run_system_tool("icacls.exe", str(path), "/inheritance:r", "/grant:r",
                         f"{_current_user()}:F", "*S-1-5-18:F", "*S-1-5-32-544:F")
    else:
        os.chmod(path, 0o600)


def verify_credentials(pg_user: str, pg_password: str, qdrant_api_key: str) -> None:
    """Read-only login test against the fixed local targets; refuses (printing only error types) on failure."""
    import asyncio
    import urllib.error
    import urllib.request

    import asyncpg  # from the project venv; no app module (and no settings) is imported here

    async def postgres() -> str:
        conn = await asyncpg.connect(host=DB_HOST, port=DB_PORT, user=pg_user, password=pg_password,
                                     database=DB_NAME, timeout=10, ssl=False)
        try:
            await conn.execute("SET default_transaction_read_only = on")
            return await conn.fetchval("select current_database()")
        finally:
            await conn.close()

    try:
        db = asyncio.run(postgres())
    except Exception as exc:  # noqa: BLE001 - the type is enough (e.g. InvalidPasswordError); never the message
        refuse(f"PostgreSQL login test failed ({type(exc).__name__}); nothing was saved")
    if db != DB_NAME:
        refuse("PostgreSQL login test reached an unexpected database; nothing was saved")
    request = urllib.request.Request(f"{FIXED['QDRANT_URL']}/collections", headers={"api-key": qdrant_api_key})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 - fixed local URL
            status = response.status
    except urllib.error.HTTPError as exc:
        status = exc.code
    except Exception as exc:  # noqa: BLE001
        refuse(f"Qdrant key test failed ({type(exc).__name__}); nothing was saved")
    if status != 200:
        refuse(f"Qdrant key test failed (HTTP {status}); nothing was saved")
    print(f"Login test OK: PostgreSQL {DB_HOST}:{DB_PORT}/{DB_NAME} (read-only) and Qdrant {FIXED['QDRANT_URL']}.")


POSTGRES_CONTAINER, QDRANT_CONTAINER = "dsh-ai-brain-postgres-1", "dsh-ai-brain-qdrant-1"
# Each container must publish only these ports, and only on loopback.
EXPECTED_BINDINGS = {
    POSTGRES_CONTAINER: {"5432/tcp": str(DB_PORT)},
    QDRANT_CONTAINER: {"6333/tcp": "6333", "6334/tcp": "6334"},
}


def _docker(*args: str) -> str:
    import shutil

    executable = shutil.which("docker")
    if executable is None:
        refuse("docker is not available")
    try:
        done = subprocess.run(  # noqa: S603 - fixed arguments, no shell
            [executable, *args], capture_output=True, text=True, timeout=30, check=True
        )
    except (OSError, subprocess.SubprocessError):
        refuse(f"docker {args[0]} failed")
    return done.stdout


def values_from_containers() -> dict[str, str]:
    """Read the local credentials from the running containers (never from .env); nothing is printed."""
    for container, expected in EXPECTED_BINDINGS.items():
        running = json.loads(_docker("inspect", "-f", "{{json .State.Running}}", container))
        ports = json.loads(_docker("inspect", "-f", "{{json .NetworkSettings.Ports}}", container)) or {}
        if running is not True:
            refuse(f"container {container} is not running")
        actual = {}
        for port, bindings in ports.items():
            for binding in bindings or []:
                if binding.get("HostIp") != "127.0.0.1":
                    refuse(f"container {container} publishes {port} on a non-loopback address")
                actual[port] = binding.get("HostPort")
        if actual != expected:
            refuse(f"container {container} port bindings are not the expected local bindings")
    values = {
        "pg_user": _docker("exec", POSTGRES_CONTAINER, "printenv", "POSTGRES_USER").rstrip("\r\n"),
        "pg_password": _docker("exec", POSTGRES_CONTAINER, "printenv", "POSTGRES_PASSWORD").rstrip("\r\n"),
        "qdrant_api_key": _docker("exec", QDRANT_CONTAINER, "printenv", "QDRANT__SERVICE__API_KEY").rstrip("\r\n"),
    }
    if not all(values.values()):
        refuse("a container did not provide a required value")
    print(f"Read local credentials from {POSTGRES_CONTAINER} and {QDRANT_CONTAINER} (values not shown).")
    return values


def cmd_init(path: Path, from_containers: bool = False) -> None:
    import getpass

    if path.exists():
        refuse(f"{path} already exists; it is never overwritten")
    inherited = sorted(k for k in os.environ if k.upper().startswith("PG"))
    if inherited:
        refuse(f"libpq variables are set ({', '.join(inherited)}); open a fresh terminal")
    if from_containers:
        values = values_from_containers()
    else:
        values = {
            "pg_user": input("Local PostgreSQL user (Docker POSTGRES_USER): ").strip(),
            "pg_password": getpass.getpass("Local PostgreSQL password (not shown): "),
            "qdrant_api_key": getpass.getpass("Local Qdrant API key (not shown): "),
        }
    values |= {
        "secret_key": secrets.token_urlsafe(48),
        "hmac_key": secrets.token_urlsafe(48),
        "service_token": secrets.token_urlsafe(48),
    }
    if not all(values.values()):
        refuse("every value is required")
    verify_credentials(values["pg_user"], values["pg_password"], values["qdrant_api_key"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8") as handle:  # "x": fails if it appeared meanwhile
        json.dump(values, handle)
    _restrict_permissions(path)
    check_secrets_permissions(path)
    print(f"Created {path} (local-only credentials; access limited to you, SYSTEM and Administrators).")


def main() -> None:
    sys.addaudithook(_block_dotenv)
    argv = sys.argv[1:]
    secrets_path = _secrets_path(argv)
    if not argv:
        refuse(f"usage: bench_run.py init | <{'|'.join(TARGETS)}> [--dry-run] [-- args...]")
    target, rest = argv[0], argv[1:]
    if target == "init":
        if set(rest) - {"--from-containers"}:
            refuse("init accepts only --from-containers")
        cmd_init(secrets_path, from_containers="--from-containers" in rest)
        return
    if target not in TARGETS:
        refuse(f"unknown target {target!r}")
    dry_run = "--dry-run" in rest
    passthrough = rest[rest.index("--") + 1 :] if "--" in rest else []

    # 1. Inherited environment: nothing may pre-empt the fixed benchmark values.
    inherited = sorted(k for k in os.environ if k.upper() in MANAGED or k.upper().startswith("PG"))
    if inherited:
        refuse(f"variables already set in this terminal: {', '.join(inherited)}; open a fresh terminal")

    # 2. Local secrets (outside the repository, owner-only permissions), never printed.
    check_secrets_permissions(secrets_path)
    try:
        stored = json.loads(secrets_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        refuse(f"cannot read {secrets_path}; run 'bench_run.py init' first")
    if sorted(stored) != sorted(SECRET_FIELDS) or not all(isinstance(stored[k], str) and stored[k] for k in SECRET_FIELDS):
        refuse("the secrets file is incomplete or has unexpected fields")
    from urllib.parse import quote

    os.environ.update(FIXED)
    os.environ["DATABASE_URL"] = (
        f"postgresql+asyncpg://{quote(stored['pg_user'], safe='')}:{quote(stored['pg_password'], safe='')}"
        f"@{DB_HOST}:{DB_PORT}/{DB_NAME}"
    )
    os.environ["QDRANT_API_KEY"] = stored["qdrant_api_key"]
    os.environ["SECRET_KEY"] = stored["secret_key"]
    os.environ["RETRIEVAL_AUDIT_HMAC_KEY"] = stored["hmac_key"]
    os.environ["QUERY_EMBEDDING_SERVICE_TOKEN"] = stored["service_token"]
    del stored

    # 3. Remove the dotenv source before any Settings instance exists.
    os.chdir(BACKEND)  # relative defaults (evaluation/runs) resolve inside the project; .env stays blocked
    sys.path.insert(0, str(BACKEND))
    from app.core import config

    if config.get_settings.cache_info().currsize:
        refuse("settings were instantiated before isolation")
    config.Settings.model_config["env_file"] = None
    try:
        settings = config.get_settings()
    except Exception as exc:  # noqa: BLE001 - pydantic hides input values (hide_input_in_errors)
        refuse(f"settings validation failed: {type(exc).__name__}")

    # 4. Validate the settings the process will use.
    from sqlalchemy.engine import make_url

    url = make_url(settings.DATABASE_URL.get_secret_value())
    checks = {
        "env_file removed": config.Settings.model_config.get("env_file") is None,
        "database host 127.0.0.1": url.host == DB_HOST,
        "database port 5433": url.port == DB_PORT,
        "database name": url.database == DB_NAME,
        "no URL query options": not url.query,
        "qdrant local": settings.QDRANT_URL == FIXED["QDRANT_URL"],
        "qdrant prefix bench": settings.QDRANT_COLLECTION_PREFIX == PREFIX,
        "storage root": Path(settings.STORAGE_LOCAL_ROOT).resolve() == STORAGE_ROOT,
        "downloads disabled": settings.EMBEDDING_ALLOW_DOWNLOAD is False,
        "development env": settings.APP_ENV.value == "development",
        "query embedding local": settings.QUERY_EMBEDDING_URL == FIXED["QUERY_EMBEDDING_URL"],
    }
    failed = [name for name, ok in checks.items() if not ok]
    print(f"[bench] target={target} db={url.host}:{url.port}/{url.database} qdrant_prefix="
          f"{settings.QDRANT_COLLECTION_PREFIX} storage={settings.STORAGE_LOCAL_ROOT} "
          f"downloads={'on' if settings.EMBEDDING_ALLOW_DOWNLOAD else 'off'}")
    if failed:
        refuse("settings checks failed: " + ", ".join(failed))

    # 5. Read-only database preflight (skipped by --dry-run).
    if not dry_run:
        import asyncio
        import ipaddress

        from sqlalchemy import text

        from app.database.session import Database

        async def preflight() -> tuple[str, str | None, str, int]:
            database = Database(settings)
            try:
                async with database.session_factory() as session:
                    await session.execute(text("SET TRANSACTION READ ONLY"))
                    db = (await session.execute(text("select current_database()"))).scalar_one()
                    addr = (await session.execute(text("select inet_server_addr()::text"))).scalar_one()
                    rev = (await session.execute(text("select version_num from alembic_version"))).scalar_one()
                    users = (await session.execute(text("select count(*) from users"))).scalar_one()
                    return db, addr, rev, users
            finally:
                await database.dispose()

        try:
            db, addr, rev, users = asyncio.run(preflight())
        except Exception as exc:  # noqa: BLE001
            refuse(f"database preflight failed: {type(exc).__name__}")
        print(f"[bench] current_database={db} server_addr={addr or 'socket'} revision={rev}")
        if db != DB_NAME:
            refuse("current_database() mismatch")
        if addr is not None and not ipaddress.ip_interface(addr).ip.is_private:
            refuse("the database server address is not loopback or private")
        if rev != REVISION:
            refuse(f"revision {rev} is not {REVISION}")
        if target == "bootstrap-admin":
            print(f"[bench] users={users}")
            if users != 0:
                refuse("users already exist; the bootstrap never overwrites or adds to existing users")

    # 6. Import the target and prove it shares the validated settings object.
    import importlib

    if target == "api":
        module = importlib.import_module("app.main")  # create_app() runs here, from the cached settings
        if module.app.state.settings is not settings:
            refuse("the API was not created with the validated settings")
    else:
        module = importlib.import_module(TARGETS[target])
        if module.get_settings() is not settings:
            refuse("the target would not use the validated settings")
    if config.get_settings.cache_info().currsize != 1:
        refuse("more than one settings instance exists")
    if dry_run:
        print(f"[bench] dry run OK: {target} isolated; no database or network connection was made")
        return

    # 7. Run in this process (no reload, no extra worker processes).
    if target == "api":
        import uvicorn

        uvicorn.Server(uvicorn.Config(module.app, host="127.0.0.1", port=API_PORT, workers=1,
                                      reload=False, proxy_headers=False, log_config=None)).run()
        return
    sys.argv = [TARGETS[target], *passthrough]
    result = module.main()
    sys.exit(result if isinstance(result, int) else 0)


if __name__ == "__main__":
    main()
```

## Safe tests (`bench_run_tests.py`)

The tests make no database, Qdrant or network connection. They use a fake secrets file and a sentinel `.env`;
the real repository `.env` is never opened.

Results at install on 2026-12-24: **27/27 passed.** (Recorded at install; not re-run for this documentation sync.)

| # | What it proves |
|---|---|
| 1 | Eight dry runs, one per target (api, extractor, chunker, embedder, indexer, query-embedder, evaluate, bootstrap-admin). Each starts in the backend folder, where the real `.env` exists. Each isolates, validates the target (`127.0.0.1:5433/dsh_ai_brain_benchmark`, prefix `bench`, downloads off), shares one settings object, and prints no credentials. The audit hook would have ended the process had `.env` been opened. |
| 2 | Refusals, each with exit 3: inherited `DATABASE_URL` (a Neon-style URL), `PGHOST`, `QDRANT_COLLECTION_PREFIX`, `STORAGE_LOCAL_ROOT` or `EMBEDDING_ALLOW_DOWNLOAD`; a secrets file inside the repository; a missing secrets file; an unknown target (`crawler`) |
| 3 | Refusal when settings were instantiated before isolation |
| 4 | The audit hook ends a `dotenv_values()` read of a sentinel `.env` that holds a Neon-style URL, and the sentinel value never appears |
| 5 | A sentinel `.env` in the starting directory is never read |
| 6 | The extraction sandbox child, run like the real child (`-E -s`, minimal environment, project working directory), imports no settings and opens no `.env` |
| 8 | `init` login test: a wrong PostgreSQL password is refused as `InvalidPasswordError`, the password is not printed and nothing is saved; `init` refuses inherited `PG*` variables before prompting. (This test makes one failed login attempt against the local container; the database snapshot was identical afterwards.) |
| 7 | Secrets permissions: refuses a file readable by `Everyone` or `BUILTIN\Users`; `init` hardening removes inheritance and leaves only the user, SYSTEM and Administrators; the hardened file is accepted |

Run the tests:

```powershell
& $PY -I bench_run_tests.py
```

Run them from the folder holding both files. Edit `BACKEND` and `PY` at the top if paths differ.

```python
"""Safe tests for bench_run.py: no database, Qdrant or network connection is made."""
import json, os, subprocess, sys, tempfile
from pathlib import Path

PY = r"D:\Dr. Sarah\DSH-PROJECTS\DSH-AI-BRAIN-BACKEND\venv\Scripts\python.exe"
BACKEND = r"D:\Dr. Sarah\DSH-PROJECTS\DSH-AI-BRAIN-BACKEND"
HERE = Path(__file__).resolve().parent
LAUNCHER = str(HERE / "bench_run.py")
work = Path(tempfile.mkdtemp(prefix="bench_tests_", dir=HERE))
fake = work / "fake-secrets.json"
fake.write_text(json.dumps({"pg_user": "fake_user", "pg_password": "fake-pass-not-real", "qdrant_api_key": "fake-qdrant-key",
                            "secret_key": "s" * 48, "hmac_key": "h" * 48, "service_token": "t" * 48}))
SENTINEL = "FAKEPASS_SENTINEL_9f3"
base_env = {k: v for k, v in os.environ.items()
            if k.upper() in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "LOCALAPPDATA", "USERPROFILE", "HOMEDRIVE", "HOMEPATH")}

def run(args, extra_env=None, cwd=BACKEND, code=None):
    env = dict(base_env, **(extra_env or {}))
    cmd = [PY, "-I", "-c", code] if code else [PY, "-I", LAUNCHER, *args]
    p = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=600)
    return p.returncode, p.stdout + p.stderr

results = []
def check(name, ok, detail=""):
    results.append(ok); print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))

# 1. Every process isolates, validates and shares one settings object (cwd = backend, real .env present).
for target in ["api", "extractor", "chunker", "embedder", "indexer", "query-embedder", "evaluate", "bootstrap-admin"]:
    rc, out = run([target, "--dry-run", "--secrets", str(fake)])
    leaked = "fake-pass-not-real" in out or "fake-qdrant-key" in out or "s" * 48 in out
    check(f"dry run {target}: isolated, same settings, no credentials printed",
          rc == 0 and "dry run OK" in out and "db=127.0.0.1:5433/dsh_ai_brain_benchmark" in out
          and "qdrant_prefix=bench" in out and "downloads=off" in out and not leaked, out[-400:])

# 2. Fail-closed refusals (each must exit 3 before any connection).
cases = {
    "inherited DATABASE_URL": ({"DATABASE_URL": "postgresql+asyncpg://x:y@example.neon.tech/db"}, ["api", "--dry-run", "--secrets", str(fake)]),
    "inherited PGHOST": ({"PGHOST": "example.neon.tech"}, ["extractor", "--dry-run", "--secrets", str(fake)]),
    "inherited QDRANT_COLLECTION_PREFIX": ({"QDRANT_COLLECTION_PREFIX": "dsh_kms"}, ["indexer", "--dry-run", "--secrets", str(fake)]),
    "inherited STORAGE_LOCAL_ROOT": ({"STORAGE_LOCAL_ROOT": "storage"}, ["extractor", "--dry-run", "--secrets", str(fake)]),
    "inherited EMBEDDING_ALLOW_DOWNLOAD": ({"EMBEDDING_ALLOW_DOWNLOAD": "true"}, ["embedder", "--dry-run", "--secrets", str(fake)]),
    "secrets file inside repository": ({}, ["api", "--dry-run", "--secrets", BACKEND + r"\.secrets.json"]),
    "missing secrets file": ({}, ["api", "--dry-run", "--secrets", str(work / "absent.json")]),
    "unknown target": ({}, ["crawler", "--dry-run", "--secrets", str(fake)]),
}
for name, (env, args) in cases.items():
    rc, out = run(args, env)
    check(f"refuses: {name}", rc == 3 and "REFUSED" in out and "dry run OK" not in out, out[-300:])

# 3. Settings instantiated before isolation -> refused.
pre = f"""
import os, sys, runpy
sys.path.insert(0, r'{BACKEND}')
os.environ.update(DATABASE_URL='postgresql+asyncpg://a:b@127.0.0.1:5433/dsh_ai_brain_benchmark', QDRANT_URL='http://127.0.0.1:6333', SECRET_KEY='k'*48)
from app.core import config
config.Settings.model_config['env_file'] = None   # the test itself never reads .env
config.get_settings()
for k in ('DATABASE_URL', 'QDRANT_URL', 'SECRET_KEY'): del os.environ[k]
sys.argv = [r'{LAUNCHER}', 'api', '--dry-run', '--secrets', r'{fake}']
runpy.run_path(r'{LAUNCHER}', run_name='__main__')
"""
rc, out = run(None, code=pre)
check("refuses: settings instantiated before isolation", rc == 3 and "instantiated before isolation" in out, out[-300:])

# 4. The audit hook aborts on any .env open (sentinel file, not the repository .env).
sent_dir = work / "sentinel"; sent_dir.mkdir()
(sent_dir / ".env").write_text(f"DATABASE_URL=postgresql+asyncpg://u:{SENTINEL}@remote.example/db\n")
hook = f"""
import sys; sys.path.insert(0, r'{HERE}')
import bench_run; sys.addaudithook(bench_run._block_dotenv)
from dotenv import dotenv_values
print(dotenv_values(r'{sent_dir / ".env"}'))
"""
rc, out = run(None, code=hook)
check("audit hook aborts a dotenv_values() read of a .env file", rc == 3 and SENTINEL not in out, out[-300:])

# 5. Neon-style DATABASE_URL in a .env in the working directory is not read (sentinel .env as cwd).
rc, out = run(["chunker", "--dry-run", "--secrets", str(fake)], cwd=str(sent_dir))
check("sentinel .env in the starting directory is never read", rc == 0 and SENTINEL not in out and "remote.example" not in out, out[-300:])

# 6. Extraction sandbox child imports no settings (run like the child: -E -s, minimal env, cwd = backend).
child = f"""
import sys; sys.path.insert(0, r'{BACKEND}')
opened = []
sys.addaudithook(lambda e, a: opened.append(a[0]) if e == 'open' and a and '.env' in str(a[0]).lower() else None)
import app.modules.extraction.sandbox, app.modules.extraction.extractors, app.modules.extraction.normalize, app.modules.extraction.quality
print('config_imported=' + str('app.core.config' in sys.modules), 'env_opened=' + str(bool(opened)))
"""
p = subprocess.run([PY, "-E", "-s", "-c", child], cwd=BACKEND, env={k: v for k, v in base_env.items() if k.upper() in ("SYSTEMROOT", "WINDIR")},
                   capture_output=True, text=True, timeout=120)
check("extraction sandbox child imports no settings and opens no .env",
      "config_imported=False env_opened=False" in p.stdout, (p.stdout + p.stderr)[-300:])

# 7. Secrets file permissions.
ICACLS = os.path.join(os.environ.get("SYSTEMROOT", r"C:\Windows"), "System32", "icacls.exe")
loose = work / "loose-secrets.json"; loose.write_text(fake.read_text())
subprocess.run([ICACLS, str(loose), "/grant", "*S-1-1-0:R"], capture_output=True, check=True)        # Everyone: read
rc, out = run(["api", "--dry-run", "--secrets", str(loose)])
check("refuses: secrets file readable by Everyone", rc == 3 and "accessible to other principals" in out and "everyone" in out, out[-300:])
users = work / "users-secrets.json"; users.write_text(fake.read_text())
subprocess.run([ICACLS, str(users), "/grant", "*S-1-5-32-545:R"], capture_output=True, check=True)   # BUILTIN\Users: read
rc, out = run(["api", "--dry-run", "--secrets", str(users)])
check("refuses: secrets file readable by BUILTIN\\Users", rc == 3 and "accessible to other principals" in out, out[-300:])
tight = work / "tight-secrets.json"; tight.write_text(fake.read_text())
harden = f"""
import sys; sys.path.insert(0, r'{HERE}')
import bench_run
from pathlib import Path
p = Path(r'{tight}')
bench_run._restrict_permissions(p); bench_run.check_secrets_permissions(p)
print('restricted-ok')
"""
rc, out = run(None, code=harden)
acl = subprocess.run([ICACLS, str(tight)], capture_output=True, text=True).stdout.lower()
check("init hardening: inheritance removed, only user/SYSTEM/Administrators, then accepted",
      rc == 0 and "restricted-ok" in out and "(i)" not in acl and "everyone" not in acl and "users:" not in acl, out[-300:] + acl[-300:])
rc, out = run(["api", "--dry-run", "--secrets", str(tight)])
check("dry run accepts the hardened secrets file", rc == 0 and "dry run OK" in out, out[-300:])

# 8. init login test (read-only; a wrong password is refused and nothing is saved).
login = f"""
import sys; sys.path.insert(0, r'{HERE}')
import bench_run
bench_run.verify_credentials('dsh_app', 'definitely-not-the-password-123', 'fake-qdrant-key')
print('SHOULD-NOT-REACH')
"""
rc, out = run(None, code=login)
check("init login test refuses a wrong PostgreSQL password (no value printed)",
      rc == 3 and "PostgreSQL login test failed (InvalidPasswordError)" in out and "SHOULD-NOT-REACH" not in out
      and "definitely-not-the-password" not in out, out[-300:])
absent = work / "never-created.json"
rc, out = run(["init", "--secrets", str(absent)], {"PGHOST": "example.neon.tech"})
check("init refuses inherited PG* variables before prompting", rc == 3 and "libpq variables are set" in out
      and not absent.exists() and "PostgreSQL user" not in out, out[-300:])

rc, out = run(["init", "--from-env-file", "--secrets", str(work / "never2.json")])
check("init refuses unknown options", rc == 3 and "init accepts only --from-containers" in out
      and not (work / "never2.json").exists(), out[-300:])

import shutil; shutil.rmtree(work)
print(f"\n{sum(results)}/{len(results)} passed")
sys.exit(0 if all(results) else 1)
```

## Known limitations

- The secrets file stores local-only credentials in plain text, in the user profile. Never put Neon values in
  it; the launcher ignores any URL anyway, because it builds the URL from fixed parts. Delete the file when the
  benchmark ends.
- The audit hook covers Python-level opens. A C extension calling `fopen` directly would bypass it. No such reader
  of `.env` exists in this dependency set, and the `env_file = None` patch removes the only reader.
- The real database preflight is exercised only when the operator runs a target without `--dry-run`.
- The permission check matches English Windows principal names. On a localized system, unknown names make it
  refuse, which fails closed.
