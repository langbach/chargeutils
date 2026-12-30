"""Regression cases for diff selection and exact coverage floors."""

import subprocess

import pytest

from scripts.check_coverage import added_lines, check, counts, evaluate


def test_new_code_counts_only_changed_executable_lines_and_branch_origins(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)

    def commit(contents):
        path.write_text(contents)
        subprocess.run(["git", "add", "example.py"], check=True)
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=Tester",
                "-c",
                "user.email=test@example.invalid",
                "commit",
                "-qm",
                "fixture",
            ],
            check=True,
        )

    subprocess.run(["git", "init", "-q"], check=True)
    path = tmp_path / "example.py"
    commit("old\nkeep\nremove\nkeep\n")
    commit("new\nkeep\nkeep\nmore\n# comment\n")
    changed = added_lines("HEAD^", "example.py")
    assert changed == {1, 4, 5}
    data = {
        "executed_lines": [1, 2],
        "missing_lines": [3, 4],
        "executed_branches": [[1, 2]],
        "missing_branches": [[1, 4], [2, 4]],
    }
    sample = counts(data, changed)
    assert sample == [1, 1, 1, 1]
    assert check("patch", [sample], (95, 90)) == ["patch lines", "patch branches"]


def test_exact_thresholds_and_empty_diffs():
    assert not check("patch", [[95, 5, 9, 1]], (95, 90))
    assert not check("patch", [[0, 0, 0, 0]], (95, 90))
    assert check("patch", [[94999, 5001, 9, 1]], (95, 90)) == ["patch lines"]
    assert check("safety", [[1000, 0, 999, 1]], (100, 100)) == ["safety branches"]


def test_missing_data_fails_closed():
    with pytest.raises(ValueError, match="Branch coverage"):
        evaluate("library", {"meta": {"branch_coverage": False}}, None)
    with pytest.raises(ValueError, match="missing coverage"):
        evaluate("library", {"meta": {"branch_coverage": True}, "files": {}}, None)
