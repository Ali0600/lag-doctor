"""Which build of lag-doctor is running (lagdoctor/build.py): an install's stamp, a checkout's .git read as files, or
nothing. Every tree here is made up under the test's own folder: the red-first copy of the repo has no .git, and no
test reads this checkout's."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

import lagdoctor
from lagdoctor import build, cli

A = "0123456789abcdef0123456789abcdef01234567"
B = "fedcba9876543210fedcba9876543210fedcba98"


def stamp(root: Path, data) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / build.STAMP_NAME).write_bytes(data if isinstance(data, bytes) else json.dumps(data).encode("utf-8"))
    return root


def repo(root: Path, head: str, refs: dict[str, str] | None = None, packed: str | None = None) -> Path:
    git = root / ".git"
    (git / "refs" / "heads").mkdir(parents=True)
    (git / "HEAD").write_text(head, encoding="utf-8")
    for ref, commit in (refs or {}).items():
        (git / ref).parent.mkdir(parents=True, exist_ok=True)
        (git / ref).write_text(commit + "\n", encoding="utf-8")
    if packed is not None:
        (git / "packed-refs").write_text(packed, encoding="utf-8")
    return root


def test_an_install_names_the_commit_its_stamp_holds(tmp_path):
    assert build.identity(stamp(tmp_path, {"commit": A})) == {"kind": "installer", "commit": A}


@pytest.mark.parametrize("data", [{"commit": A.upper()}, {"commit": A[:39]}, {"commit": A + "0"}, {"commit": 5},
                                  {"sha": A}, [A], b"not json", b"\xff\xfe", b"[" * 4000,
                                  # past the cap, though its first 4 KB alone would read as a stamp
                                  json.dumps({"commit": A}).encode() + b" " * 5000])
def test_a_stamp_that_cannot_be_read_leaves_the_installs_commit_unknown(tmp_path, data):
    assert build.identity(stamp(tmp_path, data)) == {"kind": "installer", "commit": None}


def test_the_stamp_wins_over_a_git_folder_beside_it(tmp_path):
    repo(tmp_path, "ref: refs/heads/main\n", {"refs/heads/main": B})
    assert build.identity(stamp(tmp_path, {"commit": A})) == {"kind": "installer", "commit": A}


def test_a_checkout_names_its_branchs_commit(tmp_path):
    assert build.identity(repo(tmp_path, "ref: refs/heads/main\n", {"refs/heads/main": A})) == {
        "kind": "checkout", "commit": A}


def test_a_packed_branch_is_read_from_the_packed_refs(tmp_path):
    packed = f"# pack-refs with: peeled fully-peeled sorted\n{B} refs/heads/other\n{A} refs/heads/main\n^{B}\n"
    # (no loose refs/heads/main below: repo() makes only the folder)
    assert build.identity(repo(tmp_path, "ref: refs/heads/main\n", packed=packed))["commit"] == A
    # A loose ref is newer than its packed copy.
    loose = tmp_path / "again"
    assert build.identity(repo(loose, "ref: refs/heads/main\n", {"refs/heads/main": B}, packed))["commit"] == B


def test_a_detached_head_is_its_own_commit(tmp_path):
    assert build.identity(repo(tmp_path, A + "\n"))["commit"] == A


@pytest.mark.parametrize("relative", [True, False])
def test_a_worktree_is_read_through_its_gitdir_and_the_shared_folder(tmp_path, relative):
    common = tmp_path / "main" / ".git"
    (common / "refs" / "heads").mkdir(parents=True)
    (common / "packed-refs").write_text(f"{A} refs/heads/feature\n", encoding="utf-8")
    own = common / "worktrees" / "wt"
    own.mkdir(parents=True)
    (own / "HEAD").write_text("ref: refs/heads/feature\n", encoding="utf-8")
    (own / "commondir").write_text("../..\n", encoding="utf-8")
    checkout = tmp_path / "wt"
    checkout.mkdir()
    (checkout / ".git").write_text(f"gitdir: {'../main/.git/worktrees/wt' if relative else own}\n", encoding="utf-8")
    assert build.identity(checkout) == {"kind": "checkout", "commit": A}
    (common / "refs" / "heads" / "feature").write_text(B + "\n", encoding="utf-8")       # loose, in the shared folder
    assert build.identity(checkout)["commit"] == B


@pytest.mark.parametrize("head, refs", [
    ("ref: refs/heads/gone\n", {}), ("ref: refs/heads/main\n", {"refs/heads/main": "not a commit"}),
    ("ref: refs/heads/../../outside\n", {}), ("ref: HEAD\n", {}), ("something else\n", {}), ("", {}),
    ("ref: refs/heads/main" + " " * 5000, {"refs/heads/main": A})])
def test_a_head_that_names_no_commit_leaves_the_checkouts_commit_unknown(tmp_path, head, refs):
    root = repo(tmp_path / "co", head, refs)
    # Where refs/heads/../../outside would land: a commit there must never be read as the branch's.
    (root / ".git" / "outside").write_text(A + "\n", encoding="utf-8")
    assert build.identity(root) == {"kind": "checkout", "commit": None}


def test_a_git_file_that_names_no_folder_leaves_the_commit_unknown(tmp_path):
    (tmp_path / ".git").write_text("not a gitdir line\n", encoding="utf-8")
    assert build.identity(tmp_path) == {"kind": "checkout", "commit": None}


@pytest.mark.parametrize("where", ["gitdir", "commondir"])
def test_a_nul_in_a_git_path_leaves_the_commit_unknown_and_never_raises(tmp_path, where):
    own = repo(tmp_path / "main", "ref: refs/heads/main\n") / ".git"
    checkout = tmp_path / "wt"
    checkout.mkdir()
    if where == "gitdir":
        (checkout / ".git").write_text("gitdir: wt" + chr(0) + "x\n", encoding="utf-8")
    else:
        (checkout / ".git").write_text(f"gitdir: {own}\n", encoding="utf-8")
        (own / "commondir").write_text(".." + chr(0) + "\n", encoding="utf-8")
    assert build.identity(checkout) == {"kind": "checkout", "commit": None}


def test_a_loose_ref_that_names_no_commit_is_never_read_from_its_packed_copy(tmp_path):
    # As git reads it: a loose ref that exists decides. Empty after a crash, it names no commit.
    root = repo(tmp_path, "ref: refs/heads/main\n", {"refs/heads/main": ""}, packed=f"{A} refs/heads/main\n")
    assert build.identity(root) == {"kind": "checkout", "commit": None}


def test_a_wheel_names_no_build(tmp_path):
    assert build.identity(tmp_path) == {"kind": "other", "commit": None}


def test_the_running_code_is_looked_for_beside_its_own_package():
    assert build._root() == Path(lagdoctor.__file__).resolve().parents[1]


@pytest.mark.parametrize("kind, commit, said", [
    ("installer", A, "built from commit 0123456789ab"), ("checkout", A, "a checkout at commit 0123456789ab"),
    ("other", A, "commit 0123456789ab"), ("installer", None, None), ("installer", A.upper(), None),
    ("checkout", "x", None)])
def test_a_build_is_said_by_its_short_commit(kind, commit, said):
    assert build.describe(kind, commit) == said


@pytest.mark.parametrize("me, said", [
    ({"kind": "installer", "commit": A}, f"lag-doctor {lagdoctor.__version__} (built from commit 0123456789ab)"),
    ({"kind": "checkout", "commit": A}, f"lag-doctor {lagdoctor.__version__} (a checkout at commit 0123456789ab)"),
    ({"kind": "installer", "commit": None},
     f"lag-doctor {lagdoctor.__version__} (its build stamp could not be read)"),
    ({"kind": "checkout", "commit": None}, f"lag-doctor {lagdoctor.__version__}"),
    ({"kind": "other", "commit": None}, f"lag-doctor {lagdoctor.__version__}")])
def test_version_names_the_build(monkeypatch, capsys, me, said):
    monkeypatch.setattr(build, "identity", lambda root=None: me)
    with pytest.raises(SystemExit) as stop:
        cli.build_parser().parse_args(["--version"])
    assert stop.value.code == 0 and capsys.readouterr().out.strip() == said
