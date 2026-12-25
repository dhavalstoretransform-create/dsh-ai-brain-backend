"""The retrieval evaluation CLI refuses to score a synthetic dataset unless asked to."""

import asyncio
from pathlib import Path

import pytest

from app.core.config import Settings
from scripts import evaluate_retrieval as cli

FIXTURE = Path(__file__).resolve().parents[2] / "evaluation" / "datasets" / "synthetic-fixture-v0.json"


class Connected(Exception):
    pass


def _no_services(settings: Settings) -> None:
    raise Connected


def test_a_synthetic_dataset_is_refused_before_anything_connects(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "Services", _no_services)
    monkeypatch.setattr(cli, "ensure_local_database", _no_services)
    args = cli.parser().parse_args(
        ["run", str(FIXTURE), "--agent", "x", "--email", "e@example.com", "--output-dir", str(tmp_path)]
    )

    assert asyncio.run(cli.cmd_run(args, settings)) == 2
    assert "--allow-synthetic" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_allow_synthetic_lets_the_run_go_ahead(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(cli, "Services", _no_services)
    monkeypatch.setattr(cli, "ensure_local_database", _no_services)
    args = cli.parser().parse_args(
        ["run", str(FIXTURE), "--agent", "x", "--email", "e@example.com", "--output-dir", str(tmp_path),
         "--allow-synthetic"]
    )  # fmt: skip

    with pytest.raises(Connected):  # got past the gate, to the local-database check
        asyncio.run(cli.cmd_run(args, settings))
