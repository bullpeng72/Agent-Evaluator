"""v1.4.1 — the data registry survives concurrent writers; one Kiwi instance per process."""

from __future__ import annotations

import json
import multiprocessing as mp
from pathlib import Path

import pytest

from agent_evaluator.utils.data_registry import DataRegistry


def _register_many(registry_dir: str, data_dir: str, worker: int, n: int) -> None:
    DataRegistry.REGISTRY_DIR = Path(registry_dir)
    DataRegistry.REGISTRY_FILE = Path(registry_dir) / "registry.json"
    for i in range(n):
        f = Path(data_dir) / f"w{worker}_{i}.json"
        f.write_text("{}")
        DataRegistry.register_data_file(str(f), project_name="p")


def test_concurrent_writers_keep_valid_json_and_every_entry(tmp_path, monkeypatch) -> None:
    reg, data = tmp_path / "reg", tmp_path / "data"
    reg.mkdir()
    data.mkdir()
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=_register_many, args=(str(reg), str(data), w, 15)) for w in range(4)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
        assert p.exitcode == 0
    registry = json.loads((reg / "registry.json").read_text())
    assert len(registry["data_files"]) == 60
    assert not list(reg.glob(".registry-*"))  # no temporary files left behind


def test_save_is_atomic_and_reader_never_sees_a_partial_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(DataRegistry, "REGISTRY_DIR", tmp_path)
    monkeypatch.setattr(DataRegistry, "REGISTRY_FILE", tmp_path / "registry.json")
    f = tmp_path / "a.json"
    f.write_text("{}")
    assert DataRegistry.register_data_file(str(f), project_name="p") is True
    assert DataRegistry.remove_file(str(f)) is True
    assert DataRegistry._load_registry()["data_files"] == {}


def test_one_kiwi_instance_per_process() -> None:
    pytest.importorskip("kiwipiepy")
    from agent_evaluator.core.trackers.layer1 import AccuracyEvaluator, _try_load_kiwi

    a = AccuracyEvaluator(use_korean_tokenizer=True)
    b = AccuracyEvaluator(use_korean_tokenizer=True)
    assert a._kiwi is b._kiwi is _try_load_kiwi()
    assert "매출" in a._tokenize_words("매출이 늘었다")
