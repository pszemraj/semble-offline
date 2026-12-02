import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock

import pytest

from benchmarks import run_benchmark
from benchmarks import speed_benchmark as benchmark
from benchmarks.baselines import ablations
from benchmarks.data import Task
from semble._offline import bundled_model_id


@pytest.fixture
def saved_results(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    """Stub the tool timings and collect saved result payloads."""
    saves: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        benchmark, "available_repo_specs", lambda: {r: SimpleNamespace(language="x") for r in benchmark._REPOS}
    )
    monkeypatch.setattr(benchmark, "load_tasks", lambda repo_specs: [])
    monkeypatch.setattr(benchmark, "_run_tool", lambda tool, spec, tasks, index, model: ((1.0, (1.0, 2.0)), index))
    monkeypatch.setattr(benchmark, "save_results", lambda name, payload: saves.append((name, payload)) or "out.json")
    return saves


def test_speed_benchmark_saves_only_unfiltered_runs(
    saved_results: list[tuple[str, dict[str, object]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A --repo run leaves the full-run results file alone; an unfiltered run saves the repos it covered."""
    repo = benchmark._REPOS[0]

    monkeypatch.setattr(sys, "argv", ["speed_benchmark", "--tools", "ripgrep", "--repo", repo])
    benchmark.main()
    assert saved_results == []

    monkeypatch.setattr(sys, "argv", ["speed_benchmark", "--tools", "ripgrep"])
    benchmark.main()
    assert [(name, payload["repos"]) for name, payload in saved_results] == [("speed", benchmark._REPOS)]


def test_speed_benchmark_runs_semble_with_bundled_model(
    monkeypatch: pytest.MonkeyPatch, tmp_py_file: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The Semble-only entry point indexes and searches without a transformer baseline."""
    repo = benchmark._REPOS[0]
    spec = SimpleNamespace(language="python", benchmark_dir=tmp_py_file.parent)
    task = Task(repo=repo, language="python", query="add two numbers", relevant=(), secondary=(), category="semantic")
    monkeypatch.setattr(benchmark, "available_repo_specs", lambda: {repo: spec})
    monkeypatch.setattr(benchmark, "load_tasks", lambda repo_specs: [task])
    monkeypatch.setitem(sys.modules, "sentence_transformers", None)
    monkeypatch.delenv("SEMBLE_MODEL_NAME", raising=False)
    monkeypatch.setattr(sys, "argv", ["speed_benchmark", "--tools", "semble", "--repo", repo])

    benchmark.main()
    assert "p50=" in capsys.readouterr().err


@pytest.mark.parametrize("runner", [run_benchmark, ablations])
def test_results_identify_bundled_model(runner: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_py_file: Path) -> None:
    """Quality and ablation results identify the same weights across installations."""
    spec = SimpleNamespace(language="python", benchmark_dir=tmp_py_file.parent)
    task = Task(
        repo="example", language="python", query="add two numbers", relevant=(), secondary=(), category="semantic"
    )
    monkeypatch.setattr(runner, "load_filtered_tasks", lambda *_: ({"example": spec}, [task]))
    save = Mock()
    monkeypatch.setattr(runner, "save_results", save)
    monkeypatch.delenv("SEMBLE_MODEL_NAME", raising=False)
    monkeypatch.setattr(sys, "argv", [runner.__name__])

    runner.main()
    assert save.call_args.args[1]["model"] == bundled_model_id()
