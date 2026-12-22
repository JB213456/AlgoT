import pathlib
import subprocess
import sys

from market_data_db.schema import Dataset

# The script's own docstring usage is `python -m scripts.init_unified_db` run
# from Data/Database -- match that so this test exercises the real invocation.
DATABASE_ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_init_unified_db_creates_dataset_tables(tmp_path):
    db_path = tmp_path / "new" / "market_data.duckdb"
    result = subprocess.run(
        [sys.executable, "-m", "scripts.init_unified_db", "--path", str(db_path)],
        cwd=str(DATABASE_ROOT), capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert db_path.exists()
    assert f"{len(Dataset)} dataset tables" in result.stdout
    for ds in Dataset:
        assert f"observations_{ds.value}" in result.stdout


def test_init_unified_db_refuses_to_overwrite_existing_file(tmp_path):
    db_path = tmp_path / "existing.duckdb"
    db_path.write_bytes(b"not a real database")

    result = subprocess.run(
        [sys.executable, "-m", "scripts.init_unified_db", "--path", str(db_path)],
        cwd=str(DATABASE_ROOT), capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "refusing to initialise an existing file" in result.stderr
    # The pre-existing file must be left untouched, not truncated/replaced.
    assert db_path.read_bytes() == b"not a real database"
