# Copyright (c) Microsoft. All rights reserved.

"""Tests for GAIA benchmark implementation."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from agent_framework_lab_gaia import gaia_scorer
from agent_framework_lab_gaia.gaia import GAIA, _dump_json_line, _load_gaia_local, _load_json_value, _read_jsonl


class TestGAIAScorer:
    """Test the GAIA scoring function."""

    def test_numeric_exact_match(self):
        """Test numeric exact matching."""
        assert gaia_scorer("42", "42") is True
        assert gaia_scorer("42.0", "42") is True
        assert gaia_scorer("42", "42.0") is True
        assert gaia_scorer("42", "43") is False

    def test_string_normalization(self):
        """Test string normalization and matching."""
        assert gaia_scorer("Hello World", "hello world") is True
        assert gaia_scorer("Hello, World!", "helloworld") is True
        assert gaia_scorer("test", "TEST") is True
        assert gaia_scorer("test", "different") is False

    def test_list_matching(self):
        """Test list matching with comma/semicolon separation."""
        assert gaia_scorer("1,2,3", "1,2,3") is True
        assert gaia_scorer("1; 2; 3", "1,2,3") is True
        assert gaia_scorer("apple,banana", "apple,banana") is True
        assert gaia_scorer("1,2,3", "1,2,4") is False
        assert gaia_scorer("1,2", "1,2,3") is False

    def test_none_handling(self):
        """Test handling of None values."""
        assert gaia_scorer("None", "test") is False
        assert gaia_scorer("", "test") is False


def test_json_round_trip_does_not_use_installed_orjson(monkeypatch, tmp_path: Path) -> None:
    serializer = Mock(side_effect=AssertionError("orjson must not be used"))
    monkeypatch.setitem(sys.modules, "orjson", SimpleNamespace(dumps=serializer, loads=serializer))
    value = {"question": "caf\u00e9", "values": ["text", 42, None], "path": tmp_path}
    encoded = _dump_json_line(value)
    expected = {**value, "path": str(tmp_path)}
    assert _load_json_value(encoded) == expected
    assert _load_json_value(encoded.encode()) == expected
    path = tmp_path / "metadata.jsonl"
    path.write_text(f"\n{encoded}\n", encoding="utf-8")
    assert list(_read_jsonl(path)) == [expected]
    serializer.assert_not_called()


def test_parquet_without_pyarrow_has_install_command(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    (tmp_path / "metadata.parquet").touch()
    with pytest.raises(ImportError, match=r"agent-framework-lab\[gaia\]"):
        _load_gaia_local(tmp_path)


def test_download_without_huggingface_hub_has_install_command(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "huggingface_hub", None)
    gaia = GAIA(data_dir=str(tmp_path), hf_token="test-token")
    with pytest.raises(ImportError, match=r"agent-framework-lab\[gaia\]"):
        gaia._ensure_data()


def test_local_jsonl_does_not_need_dataset_download_dependencies(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setitem(sys.modules, "pyarrow", None)
    monkeypatch.setitem(sys.modules, "huggingface_hub", None)
    record = {"task_id": "1", "Question": "What is 6 times 7?", "Final answer": "42", "Level": 1}
    (tmp_path / "metadata.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")
    gaia = GAIA(data_dir=str(tmp_path))
    assert gaia._ensure_data() == tmp_path
    assert _load_gaia_local(tmp_path)[0].answer == "42"
