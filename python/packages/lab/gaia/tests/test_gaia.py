# Copyright (c) Microsoft. All rights reserved.

"""Tests for GAIA benchmark implementation."""

from pathlib import Path

import pytest
from agent_framework_lab_gaia import gaia_scorer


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


class TestEnsureData:
    """Test local data detection in GAIA._ensure_data."""

    def test_parquet_only_data_dir_is_accepted(self, tmp_path):
        """A data dir in the parquet layout _load_gaia_local supports must not force a download (#9337)."""
        pytest.importorskip("pyarrow")
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        rows = [
            {
                "task_id": "v1",
                "Question": "What is 2+2?",
                "Final answer": "4",
                "Level": 1,
                "file_name": "",
                "Annotator Metadata": "{}",
            }
        ]
        import pyarrow as pa
        import pyarrow.parquet as pq

        pq.write_table(pa.Table.from_pylist(rows), validation / "metadata-00000-of-00001.parquet")

        runner = GAIA(data_dir=str(tmp_path))
        assert runner._ensure_data() == tmp_path

    def test_incomplete_sharded_parquet_snapshot_forces_download(self, tmp_path, monkeypatch):
        """A partial metadata-...-of-N family must not count as ready local data (#9337)."""
        pytest.importorskip("pyarrow")
        monkeypatch.delenv("HF_TOKEN", raising=False)
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        rows = [{"task_id": "v1", "Question": "q", "Final answer": "a", "Level": 1, "file_name": ""}]

        import pyarrow as pa
        import pyarrow.parquet as pq

        # interrupted copy: only shard 0 of 2 landed
        pq.write_table(pa.Table.from_pylist(rows), validation / "metadata-00000-of-00002.parquet")

        runner = GAIA(data_dir=str(tmp_path))
        with pytest.raises(RuntimeError, match="HF_TOKEN"):
            runner._ensure_data()

        # completing the family makes the directory ready again
        pq.write_table(pa.Table.from_pylist(rows), validation / "metadata-00001-of-00002.parquet")
        assert runner._ensure_data() == tmp_path

    def test_jsonl_does_not_rescue_an_incomplete_parquet_family(self, tmp_path, monkeypatch):
        """A mixed layout must not pass on the JSONL shortcut (#9340 review).

        _load_gaia_local reads parquet first and only falls back to JSONL when
        no parquet file is present, so metadata.jsonl beside an incomplete
        sharded family would silently truncate the task set.
        """
        pytest.importorskip("pyarrow")
        monkeypatch.delenv("HF_TOKEN", raising=False)
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        rows = [{"task_id": "v1", "Question": "q", "Final answer": "a", "Level": 1, "file_name": ""}]

        import pyarrow as pa
        import pyarrow.parquet as pq

        (validation / "metadata.jsonl").write_text("{}\n", encoding="utf-8")
        # interrupted copy: only shard 0 of 2 landed beside the JSONL file
        pq.write_table(pa.Table.from_pylist(rows), validation / "metadata-00000-of-00002.parquet")

        runner = GAIA(data_dir=str(tmp_path))
        with pytest.raises(RuntimeError, match="HF_TOKEN"):
            runner._ensure_data()

        # completing the family makes the mixed directory ready again
        pq.write_table(pa.Table.from_pylist(rows), validation / "metadata-00001-of-00002.parquet")
        assert runner._ensure_data() == tmp_path

    def test_jsonl_only_layout_is_still_accepted(self, tmp_path, monkeypatch):
        """A JSONL-only directory keeps working without any parquet files (#9340 review)."""
        monkeypatch.delenv("HF_TOKEN", raising=False)
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        (validation / "metadata.jsonl").write_text("{}\n", encoding="utf-8")

        runner = GAIA(data_dir=str(tmp_path))
        assert runner._ensure_data() == tmp_path

    def _write_shard(self, validation: Path, index: int, total: int) -> None:
        import pyarrow as pa
        import pyarrow.parquet as pq

        rows = [{"task_id": "v1", "Question": "q", "Final answer": "a", "Level": 1, "file_name": ""}]
        pq.write_table(pa.Table.from_pylist(rows), validation / f"metadata-{index:05d}-of-{total:05d}.parquet")

    def _write_named_shard(self, validation: Path, name: str) -> None:
        import pyarrow as pa
        import pyarrow.parquet as pq

        rows = [{"task_id": "v1", "Question": "q", "Final answer": "a", "Level": 1, "file_name": ""}]
        pq.write_table(pa.Table.from_pylist(rows), validation / name)

    def test_sharded_family_with_a_dashed_prefix_is_still_counted(self, tmp_path, monkeypatch):
        """A family whose prefix carries extra name parts must not slip past as unsharded.

        The loader globs every metadata*.parquet file, so
        metadata-2023-validation-00000-of-00002.parquet belongs to a sharded
        family even though its prefix has more than one dash separated part.
        """
        pytest.importorskip("pyarrow")
        monkeypatch.delenv("HF_TOKEN", raising=False)
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        self._write_named_shard(validation, "metadata-2023-validation-00000-of-00002.parquet")

        runner = GAIA(data_dir=str(tmp_path))
        with pytest.raises(RuntimeError, match="HF_TOKEN"):
            runner._ensure_data()

        self._write_named_shard(validation, "metadata-2023-validation-00001-of-00002.parquet")
        assert runner._ensure_data() == tmp_path

    def test_corrupt_shard_disqualifies_a_complete_looking_family(self, tmp_path, monkeypatch):
        """A shard that cannot be read must force the download path.

        The loader skips a shard whose read fails and would run the benchmark
        over the remaining shards, so a complete looking name is not enough.
        """
        pytest.importorskip("pyarrow")
        monkeypatch.delenv("HF_TOKEN", raising=False)
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        self._write_shard(validation, 0, 2)
        (validation / "metadata-00001-of-00002.parquet").write_bytes(b"this is not a parquet file")

        runner = GAIA(data_dir=str(tmp_path))
        with pytest.raises(RuntimeError, match="HF_TOKEN"):
            runner._ensure_data()

    def test_sharded_family_missing_shard_zero_forces_download(self, tmp_path, monkeypatch):
        """A family holding every index except zero must not count as complete."""
        pytest.importorskip("pyarrow")
        monkeypatch.delenv("HF_TOKEN", raising=False)
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        self._write_shard(validation, 1, 2)
        self._write_shard(validation, 2, 2)

        runner = GAIA(data_dir=str(tmp_path))
        with pytest.raises(RuntimeError, match="HF_TOKEN"):
            runner._ensure_data()

    def test_sharded_family_with_mixed_totals_forces_download(self, tmp_path, monkeypatch):
        """Files in one family declaring different totals describe an incoherent copy."""
        pytest.importorskip("pyarrow")
        monkeypatch.delenv("HF_TOKEN", raising=False)
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        # Three distinct indexes against a largest declared total of three, so a
        # count against the max total passes while the family disagrees on N.
        self._write_shard(validation, 0, 3)
        self._write_shard(validation, 1, 3)
        self._write_shard(validation, 2, 3)
        self._write_shard(validation, 2, 2)

        runner = GAIA(data_dir=str(tmp_path))
        with pytest.raises(RuntimeError, match="HF_TOKEN"):
            runner._ensure_data()

    def test_sharded_family_with_an_out_of_range_index_forces_download(self, tmp_path, monkeypatch):
        """An index at or beyond the declared total must not stand in for a missing shard."""
        pytest.importorskip("pyarrow")
        monkeypatch.delenv("HF_TOKEN", raising=False)
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        self._write_shard(validation, 0, 2)
        self._write_shard(validation, 2, 2)

        runner = GAIA(data_dir=str(tmp_path))
        with pytest.raises(RuntimeError, match="HF_TOKEN"):
            runner._ensure_data()

    def test_unsharded_file_does_not_rescue_an_incomplete_family(self, tmp_path, monkeypatch):
        """An unsharded file must not mask a partial sharded family (#9337 review)."""
        pytest.importorskip("pyarrow")
        monkeypatch.delenv("HF_TOKEN", raising=False)
        from agent_framework_lab_gaia.gaia import GAIA

        validation = tmp_path / "2023" / "validation"
        validation.mkdir(parents=True)
        rows = [{"task_id": "v1", "Question": "q", "Final answer": "a", "Level": 1, "file_name": ""}]

        import pyarrow as pa
        import pyarrow.parquet as pq

        pq.write_table(pa.Table.from_pylist(rows), validation / "metadata-00000-of-00002.parquet")
        pq.write_table(pa.Table.from_pylist(rows), validation / "metadata-extra.parquet")

        runner = GAIA(data_dir=str(tmp_path))
        with pytest.raises(RuntimeError, match="HF_TOKEN"):
            runner._ensure_data()
