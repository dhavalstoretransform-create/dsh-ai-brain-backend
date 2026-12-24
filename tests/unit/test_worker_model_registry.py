"""Worker entry points must register every ORM model they can reach (Stage 3.8.6 Phase D regression).

A worker process does not import the API routers. If its entry point does not import
``app.database.registry``, a foreign key such as ``ingestion_jobs.collection_id`` cannot find its target
table and the first flush fails with ``NoReferencedTableError``. The whole test suite imports the app,
so the check must run in a fresh interpreter per module.

The probe only imports modules and inspects ``Base.metadata``: it never builds settings, never opens a
database or network connection, runs with ``-I`` from an empty working directory (so no ``.env`` is
found) and gets an environment without database, PostgreSQL or Qdrant variables.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]

# Workers that write rows with cross-module foreign keys: they must see the complete registry.
REGISTRY_WORKERS = ["app.workers.extractor", "app.workers.chunker", "app.workers.crawler"]
# Every worker entry point: whatever it registers must at least resolve.
ALL_WORKERS = [*REGISTRY_WORKERS, "app.workers.embedder", "app.workers.indexer", "app.workers.query_embedder"]

_PROBE = r"""
import importlib, json, sys
sys.path.insert(0, sys.argv[1])
importlib.import_module(sys.argv[2])
from sqlalchemy.exc import NoReferencedTableError
from sqlalchemy.orm import configure_mappers
from app.database.base import Base

unresolved = []
for table in Base.metadata.tables.values():
    for fk in table.foreign_keys:
        try:
            fk.column
        except NoReferencedTableError:
            unresolved.append(f"{table.name}.{fk.parent.name} -> {fk.target_fullname}")
mapper_error = None
if not unresolved:
    try:
        configure_mappers()
        Base.metadata.sorted_tables
    except Exception as exc:
        mapper_error = f"{type(exc).__name__}: {exc}"
print(json.dumps({"tables": sorted(Base.metadata.tables), "unresolved": sorted(unresolved),
                  "mapper_error": mapper_error}))
"""


def _clean_env() -> dict[str, str]:
    blocked = ("DATABASE_URL", "TEST_DATABASE_URL")
    return {
        name: value
        for name, value in os.environ.items()
        if name not in blocked and not name.startswith(("PG", "QDRANT_", "TEST_QDRANT_", "DSH_"))
    }


def _probe(module: str, workdir: Path) -> dict:
    result = subprocess.run(  # noqa: S603 - fixed interpreter and arguments
        [sys.executable, "-I", "-c", _PROBE, str(BACKEND_ROOT), module],
        cwd=workdir,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"probe of {module} failed:\n{result.stderr[-2000:]}"
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def registry_tables(tmp_path_factory: pytest.TempPathFactory) -> set[str]:
    tables = set(_probe("app.database.registry", tmp_path_factory.mktemp("probe"))["tables"])
    assert tables, "the registry registered no tables"
    return tables


@pytest.mark.parametrize("module", ALL_WORKERS)
def test_worker_foreign_keys_resolve_in_fresh_process(module: str, tmp_path: Path) -> None:
    report = _probe(module, tmp_path)

    assert report["unresolved"] == [], f"{module}: unresolved foreign keys {report['unresolved']}"
    assert report["mapper_error"] is None, f"{module}: {report['mapper_error']}"


@pytest.mark.parametrize("module", REGISTRY_WORKERS)
def test_worker_registers_every_model(module: str, tmp_path: Path, registry_tables: set[str]) -> None:
    tables = set(_probe(module, tmp_path)["tables"])

    assert tables == registry_tables, f"{module}: missing {sorted(registry_tables - tables)}"


def test_probe_detects_missing_registry(tmp_path: Path) -> None:
    # Negative control: ingestion models alone reference knowledge_vector_collections (indexing module)
    # without registering it, which is the exact Phase D failure.
    report = _probe("app.modules.ingestion.models", tmp_path)

    assert any("knowledge_vector_collections" in item for item in report["unresolved"]), report["unresolved"]
