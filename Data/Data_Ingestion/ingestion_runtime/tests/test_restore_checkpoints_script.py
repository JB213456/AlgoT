"""restore-checkpoints.sh (kubernetes/ingestion/checkpoint-scripts.yaml) must
not silently start a backfill Job with an empty coverage store when Object
Storage fails -- that makes the Job re-download everything it already has."""
import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[4] / "kubernetes/ingestion/checkpoint-scripts.yaml"


def _script_body(name: str) -> str:
    """The `name: |` block scalar from the ConfigMap's data (4-space body)."""
    lines = SCRIPTS.read_text().splitlines()
    start = lines.index(f"  {name}: |") + 1
    body = []
    for line in lines[start:]:
        if line and not line.startswith("    "):
            break
        body.append(line[4:])
    return "\n".join(body) + "\n"


def _run(tmp_path, list_rc=0, list_out="checkpoints/market_data-1.sqlite3", get_rc=0, require=None):
    script = tmp_path / "restore.sh"
    script.write_text(_script_body("restore-checkpoints.sh"))
    bindir = tmp_path / "bin"
    bindir.mkdir()
    oci = bindir / "oci"
    # Fake OCI CLI: `os object list` and `os object get` with scripted results.
    oci.write_text(f"""#!/bin/sh
case "$3" in
  list) echo "{list_out}"; [ {list_rc} -eq 0 ] || echo "auth error" >&2; exit {list_rc} ;;
  get) [ {get_rc} -eq 0 ] && for a; do case "$prev" in --file) echo db > "$a";; esac; prev=$a; done; exit {get_rc} ;;
esac
""")
    oci.chmod(oci.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "CHECKPOINT_DIR": str(tmp_path / "ckpt"),
           "OCI_NAMESPACE": "ns", "BACKUP_BUCKET": "b"}
    if require:
        env["REQUIRE_CHECKPOINT"] = require
    return subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True)


@pytest.mark.parametrize("kwargs", [dict(list_rc=1, list_out=""), dict(get_rc=1)])
def test_unusable_store_fails_a_backfill_job(tmp_path, kwargs):
    result = _run(tmp_path, require="1", **kwargs)
    assert result.returncode == 1
    assert "FATAL" in result.stderr


@pytest.mark.parametrize("kwargs", [dict(list_rc=1, list_out=""), dict(get_rc=1)])
def test_unusable_store_only_warns_for_live_ingestion(tmp_path, kwargs):
    result = _run(tmp_path, **kwargs)
    assert result.returncode == 0
    assert "WARNING" in result.stderr
    assert not (tmp_path / "ckpt/market_data.sqlite3").exists()


def test_empty_bucket_is_a_normal_first_run_even_when_required(tmp_path):
    result = _run(tmp_path, list_out="null", require="1")
    assert result.returncode == 0
    assert "no checkpoint snapshot found" in result.stdout


def test_successful_restore(tmp_path):
    result = _run(tmp_path, require="1")
    assert result.returncode == 0
    assert (tmp_path / "ckpt/market_data.sqlite3").read_text().strip() == "db"
