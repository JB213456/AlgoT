"""Tests for registry-gc.sh's protection rules.

The script deletes registry manifests, and the costly mistake is deleting a
signature that a running image still needs: cosign verification then fails
on an otherwise intact image. These tests run the real script against stub
`terraform`/`oci`/`kubectl`/`docker` commands that serve fixed JSON, so no
registry or cluster is touched.

Regression (2026-12-21): the script used to read pods in `algot-data` only.
The strategies image, recorded outside arm64-digests.json and running in
`algot-strategies`, then had its signature manifests listed as "untagged,
superseded" and a plain `--apply` would have deleted them.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import textwrap

import pytest

SCRIPT = pathlib.Path(__file__).parent / "registry-gc.sh"


def digest(c: str) -> str:
    return "sha256:" + c * 64


STRAT, STRAT_IDX, STRAT_SIG = digest("1"), digest("2"), digest("3")
AGG, AGG_IDX, AGG_SIG = digest("4"), digest("5"), digest("6")
ORPHAN = digest("7")


def image(repo, d, version=None):
    return {"repository-name": repo, "digest": d, "version": version,
            "lifecycle-state": "AVAILABLE", "id": f"ocid-{d[7:15]}"}


IMAGES = [
    image("algot-strategies", STRAT, "arm64-live"),
    image("algot-strategies", STRAT_IDX, "sha256-" + STRAT[7:]),
    image("algot-strategies", STRAT_SIG),
    image("algot-signal-aggregator", AGG, "arm64-agg"),
    image("algot-signal-aggregator", AGG_IDX, "sha256-" + AGG[7:]),
    image("algot-signal-aggregator", AGG_SIG),
    image("algot-signal-aggregator", ORPHAN),
]
REPOS = [{"display-name": r, "is-public": False, "image-count": 3, "billable-size-in-gbs": 0.1}
         for r in ("algot-strategies", "algot-signal-aggregator")]
PODS = {"items": [{"metadata": {"namespace": "algot-strategies"},
                   "status": {"containerStatuses": [{"imageID": f"lhr.ocir.io/ns/algot-strategies@{STRAT}"}]}}]}
INDEXES = {"sha256-" + STRAT[7:]: [STRAT_SIG], "sha256-" + AGG[7:]: [AGG_SIG]}


def stub(path: pathlib.Path, body: str) -> None:
    path.write_text("#!/usr/bin/env python3\nimport json, os, sys, base64\n"
                    "F = os.environ['FIXTURES']\nargs = sys.argv[1:]\n" + textwrap.dedent(body))
    path.chmod(0o755)


@pytest.fixture
def env(tmp_path):
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "images.json").write_text(json.dumps({"data": {"items": IMAGES}}))
    (fixtures / "repos.json").write_text(json.dumps({"data": {"items": REPOS}}))
    (fixtures / "pods.json").write_text(json.dumps(PODS))
    (fixtures / "indexes.json").write_text(json.dumps(INDEXES))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub(bin_dir / "terraform", """
        print({"compartment_ocid": "ocid-c", "registry_endpoint": "lhr.ocir.io",
               "registry_namespace": "ns", "vault_id": "ocid-v"}[args[-1]], end="")
    """)
    stub(bin_dir / "oci", """
        if args[:4] == ["artifacts", "container", "repository", "list"]:
            print(open(F + "/repos.json").read())
        elif args[:4] == ["artifacts", "container", "image", "list"]:
            print(open(F + "/images.json").read())
        elif args[:4] == ["artifacts", "container", "image", "delete"]:
            open(F + "/deleted.txt", "a").write(args[args.index("--image-id") + 1] + "\\n")
        elif args[0] == "secrets":
            print(base64.b64encode(b"token").decode(), end="")
        else:
            sys.exit(f"unexpected oci call: {args}")
    """)
    stub(bin_dir / "kubectl", """
        if os.environ.get("KUBE_DOWN"):
            sys.exit(1)
        assert "--all-namespaces" in args, args
        print(open(F + "/pods.json").read())
    """)
    stub(bin_dir / "docker", """
        if args[0] == "login":
            sys.stdin.read()
        elif args[:3] == ["buildx", "imagetools", "inspect"]:
            tag = args[-1].rsplit(":", 1)[1]
            manifests = json.load(open(F + "/indexes.json"))[tag]
            print(json.dumps({"manifests": [{"digest": m} for m in manifests]}))
        else:
            sys.exit(f"unexpected docker call: {args}")
    """)
    digests = tmp_path / "arm64-digests.json"
    digests.write_text(json.dumps({"signal-aggregator": f"lhr.ocir.io/ns/algot-signal-aggregator@{AGG}"}))
    return {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "FIXTURES": str(fixtures),
            "TERRAFORM": str(bin_dir / "terraform"), "DIGEST_FILE": str(digests),
            "OCIR_USERNAME": "user"}


def run(env, *args, **extra):
    result = subprocess.run(["bash", str(SCRIPT), *args], env={**env, **extra},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def reclaimable(out: str) -> str:
    return out[out.index("Reclaimable"):]


def test_image_running_in_any_namespace_keeps_its_signatures(env):
    out = run(env)
    assert "(recorded + in-use)" in out
    gone = reclaimable(out)
    for kept in (STRAT, STRAT_IDX, STRAT_SIG, AGG, AGG_IDX, AGG_SIG):
        assert kept[:26] not in gone, kept
    assert ORPHAN[:26] in gone


def test_apply_deletes_only_the_orphan(env):
    run(env, "--apply")
    deleted = (pathlib.Path(env["FIXTURES"]) / "deleted.txt").read_text().split()
    assert deleted == [f"ocid-{ORPHAN[7:15]}"]


def test_unreachable_cluster_says_so_and_still_protects_recorded_digests(env):
    out = run(env, KUBE_DOWN="1")
    assert "the Kubernetes API was unreachable" in out
    gone = reclaimable(out)
    for kept in (AGG, AGG_IDX, AGG_SIG):
        assert kept[:26] not in gone
