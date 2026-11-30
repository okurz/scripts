"""Tests for src-review: queue selection, snapshots, corpus recording and replay."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "test" / "fixtures" / "src-review"
REPO = "perl/perl-Data-Dump"


@pytest.fixture
def sut(load_script):
    return load_script("src-review")


def gitea_pull(**overrides: Any) -> dict:
    payload = {
        "title": "Automatic update to Data-Dump-1.28.tar.gz",
        "body": "Check the docs\r\n",
        "user": {"login": "cpanmirror"},
        "state": "open",
        "draft": False,
        "mergeable": True,
        "merged": False,
        "merged_at": None,
        "created_at": "2026-11-21T14:29:16+01:00",
        "updated_at": "2026-11-24T17:03:45+01:00",
        "additions": 38,
        "deletions": 8,
        "changed_files": 4,
        "base": {"ref": "main", "repo": {"name": "perl-Data-Dump", "default_branch": "main"}},
        "head": {"sha": "8da7656", "ref": "autoupdate", "repo": {"full_name": "cpanmirror/perl-Data-Dump"}},
    }
    payload.update(overrides)
    return payload


def register_pull(fake_httpx, *, number: int = 1, meta: dict | None = None) -> None:
    path = f"/api/v1/repos/{REPO}"
    fake_httpx.on(f"{path}/pulls/{number}", json_body=meta or gitea_pull())
    commits = [{"sha": "8da7656", "created": "2026-11-24T15:53:50Z", "commit": {"message": "update\n"}}]
    fake_httpx.on(f"{path}/pulls/{number}/commits", json_body=commits)
    fake_httpx.on(f"{path}/issues/{number}/comments", json_body=[])
    fake_httpx.on(f"{path}/pulls/{number}/reviews", json_body=[])
    fake_httpx.on(f"{path}/pulls/{number}/files", json_body=[])
    fake_httpx.on(f"{path}/pulls/{number}.diff", text="diff --git a/x b/x\n")


def snapshot(**meta: Any) -> dict:
    return {
        "repo": REPO,
        "number": 1,
        "meta": {
            "title": "Automatic update to Data-Dump-1.28.tar.gz",
            "draft": False,
            "author": "cpanmirror",
            **meta,
        },
        "commits": [],
        "comments": [],
        "reviews": [],
        "files": [],
        "diff": "diff --git a/x b/x\n",
    }


@pytest.mark.parametrize(
    ("label", "expected"),
    [
        ("perl/perl-Data-Dump!1", ("perl/perl-Data-Dump", 1)),
        ("perl/perl-MIME-tools!42", ("perl/perl-MIME-tools", 42)),
    ],
)
def test_parse_label_accepts_owner_repo_and_number(sut, label, expected):
    ref = sut.parse_label(label)

    assert (ref.repo, ref.number) == expected
    assert ref.label == label


@pytest.mark.parametrize("label", ["perl-Data-Dump!1", "perl/perl-Data-Dump", "perl/perl-Data-Dump!x", "!1", ""])
def test_parse_label_rejects_anything_else(sut, label):
    result = CliRunner().invoke(sut.app, ["--dry-run", "--only", label])

    assert result.exit_code == 2
    assert "--only expects owner/repo!number" in result.output


def test_refs_from_search_keeps_only_the_orgs_queue(sut, mocker):
    items = [
        {"repository": {"full_name": "perl/perl-Event"}, "number": 1},
        {"repository": {"full_name": "perl/_ObsPrj"}, "number": 1289},
        {"repository": {"full_name": "devel:languages:perl/perl-Event"}, "number": 2},
    ]
    mocker.patch.object(sut, "search_issues", return_value=items)

    refs = sut.refs_from_search(mocker.Mock(), ["perl"])

    assert [ref.label for ref in refs] == ["perl/perl-Event!1"]


@pytest.mark.parametrize(
    ("title", "reasons"),
    [
        ("WIP: Automatic update to File-Path-2.19.tar.gz", ("skipped: WIP",)),
        ("wip: Automatic update", ("skipped: WIP",)),
        ("Automatic update to Event-1.29.tar.gz", ()),
    ],
)
def test_skip_reasons_reads_the_wip_marker_case_insensitively(sut, title, reasons):
    assert sut.skip_reasons({"title": title}) == reasons


def test_rows_from_pulls_reports_skips_candidates_and_drops_drafts(sut):
    pulls = [
        snapshot(title="WIP: Automatic update to Sereal-Encoder-7.004.tar.gz", draft=True),
        snapshot(title="Automatic update to a draft"),
        snapshot(title="Automatic update to Event-1.29.tar.gz"),
    ]
    pulls[1]["meta"]["draft"] = True
    pulls[2]["number"] = 2

    rows = sut.rows_from_pulls(pulls)

    assert [row.as_dict() for row in rows] == [
        {"pull": "perl/perl-Data-Dump!1", "action": "skip", "reasons": ["skipped: WIP"]},
        {"pull": "perl/perl-Data-Dump!2", "action": "candidate", "reasons": []},
    ]


def test_reduce_meta_keeps_the_facts_and_tolerates_a_deleted_fork(sut):
    reduced = sut.reduce_meta(
        gitea_pull(
            body=None,
            head={"sha": "8da7656", "ref": "autoupdate", "repo": None},
        )
    )

    assert reduced == {
        "title": "Automatic update to Data-Dump-1.28.tar.gz",
        "body": "",
        "author": "cpanmirror",
        "state": "open",
        "draft": False,
        "mergeable": True,
        "merged": False,
        "merged_at": None,
        "created_at": "2026-11-21T14:29:16+01:00",
        "updated_at": "2026-11-24T17:03:45+01:00",
        "additions": 38,
        "deletions": 8,
        "changed_files": 4,
        "repo_name": "perl-Data-Dump",
        "default_branch": "main",
        "base_ref": "main",
        "head_sha": "8da7656",
        "head_ref": "autoupdate",
        "head_repo": "",
    }


def test_snapshot_pull_reads_every_endpoint(sut, fake_httpx):
    meta = gitea_pull()
    register_pull(fake_httpx, meta=meta)
    fake_httpx.on(
        f"/api/v1/repos/{REPO}/pulls/1/commits",
        json_body=[{"sha": "8da7656", "created": "2026-11-24T15:53:50Z", "commit": {"message": "update\n"}}],
    )
    fake_httpx.on(
        f"/api/v1/repos/{REPO}/issues/1/comments",
        json_body=[{"user": {"login": "bot"}, "body": None, "created_at": "2026-11-24T15:54:00Z"}],
    )
    fake_httpx.on(
        f"/api/v1/repos/{REPO}/pulls/1/reviews",
        json_body=[{"user": {"login": "okurz"}, "state": "CHANGES_REQUESTED", "commit_id": None}],
    )
    fake_httpx.on(
        f"/api/v1/repos/{REPO}/pulls/1/files",
        json_body=[{"filename": "perl-Data-Dump.spec", "status": "changed"}],
    )

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        pull = sut.snapshot_pull(client, sut.PullRef(repo=REPO, number=1))

    assert fake_httpx.paths() == [
        f"/api/v1/repos/{REPO}/pulls/1",
        f"/api/v1/repos/{REPO}/pulls/1/commits",
        f"/api/v1/repos/{REPO}/issues/1/comments",
        f"/api/v1/repos/{REPO}/pulls/1/reviews",
        f"/api/v1/repos/{REPO}/pulls/1/files",
        f"/api/v1/repos/{REPO}/pulls/1.diff",
    ]
    assert pull["repo"] == REPO
    assert pull["number"] == 1
    assert pull["meta"] == sut.reduce_meta(meta)
    assert pull["commits"] == [{"sha": "8da7656", "created": "2026-11-24T15:53:50Z", "message": "update\n"}]
    assert pull["comments"] == [{"author": "bot", "body": "", "created_at": "2026-11-24T15:54:00Z"}]
    assert pull["reviews"] == [{"author": "okurz", "state": "CHANGES_REQUESTED", "commit_id": "", "submitted_at": ""}]
    assert pull["files"] == [{"filename": "perl-Data-Dump.spec", "status": "changed", "additions": 0, "deletions": 0}]
    assert pull["diff"] == "diff --git a/x b/x\n"


def test_record_pull_writes_the_snapshot_and_its_raw_diff(sut, tmp_path):
    pull = snapshot()

    sut.record_pull(tmp_path, pull)

    assert json.loads((tmp_path / REPO / "1.json").read_text()) == {
        key: value for key, value in pull.items() if key != "diff"
    }
    assert (tmp_path / REPO / "1.diff").read_text() == "diff --git a/x b/x\n"


def test_load_pulls_reads_a_corpus_directory(sut, tmp_path):
    sut.record_pull(tmp_path, snapshot())
    sut.record_pull(tmp_path, snapshot() | {"number": 2})

    pulls = sut.load_pulls(tmp_path)

    assert [pull["number"] for pull in pulls] == [1, 2]
    assert pulls[0]["diff"] == "diff --git a/x b/x\n"


def test_load_pulls_reads_a_bundle_file(sut, tmp_path):
    bundle = tmp_path / "snapshot.json"
    bundle.write_text(json.dumps({"pulls": [snapshot()]}))

    assert sut.load_pulls(bundle)[0]["number"] == 1


def test_report_prints_one_line_per_row(sut, capsys):
    rows = [
        sut.Row(pull="perl/perl-File-Path!1", action="skip", reasons=("skipped: WIP",)),
        sut.Row("perl/a!2", "candidate"),
    ]

    sut.report(rows, ["perl"], as_json=False)

    assert capsys.readouterr().out == "skip perl/perl-File-Path!1: skipped: WIP\ncandidate perl/a!2\n"


def test_report_prints_json_with_the_orgs(sut, capsys):
    sut.report([sut.Row("perl/a!2", "candidate")], ["perl", "devel"], as_json=True)

    assert json.loads(capsys.readouterr().out) == {
        "orgs": ["perl", "devel"],
        "rows": [{"pull": "perl/a!2", "action": "candidate", "reasons": []}],
    }


def test_cli_refuses_to_run_without_dry_run(sut):
    result = CliRunner().invoke(sut.app, [])

    assert result.exit_code == 2
    assert "error: --dry-run is the only implemented mode" in result.output


def test_cli_refuses_filters_together_with_input(sut, tmp_path):
    result = CliRunner().invoke(sut.app, ["--dry-run", "--input", str(tmp_path), "--orgs", "perl"])

    assert result.exit_code == 2
    assert "error: --input replays what was recorded" in result.output


def test_cli_replays_the_committed_corpus(sut):
    result = CliRunner().invoke(sut.app, ["--dry-run", "--input", str(CORPUS)])

    assert result.exit_code == 0
    assert result.output.splitlines() == [
        "candidate perl/perl-Business-ISBN-Data!36",
        "candidate perl/perl-Data-Dump!1",
        "candidate perl/perl-Event!1",
        "skip perl/perl-File-Path!1: skipped: WIP",
        "candidate perl/perl-JSON-Schema-Tiny!3",
        "candidate perl/perl-MIME-tools!4",
        "candidate perl/perl-Sereal-Decoder!8",
        "skip perl/perl-Sereal-Encoder!7: skipped: WIP",
        "candidate perl/perl-Statistics-CaseResampling!3",
    ]


def test_cli_snapshots_the_named_pull_requests_and_records_them(sut, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    register_pull(fake_httpx)

    result = CliRunner().invoke(sut.app, ["--dry-run", "--only", f"{REPO}!1", "--record", str(tmp_path)])

    assert result.exit_code == 0
    assert result.output == f"candidate {REPO}!1\n"
    assert json.loads((tmp_path / REPO / "1.json").read_text())["repo"] == REPO


def test_cli_snapshots_the_search_queue(sut, fake_httpx, mocker):
    mocker.patch.object(sut, "load_token", return_value="tok")
    register_pull(fake_httpx)
    fake_httpx.on(
        "/api/v1/repos/issues/search",
        json_body=[{"repository": {"full_name": REPO}, "number": 1}],
    )

    result = CliRunner().invoke(sut.app, ["--dry-run", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output) == {
        "orgs": ["perl"],
        "rows": [{"pull": f"{REPO}!1", "action": "candidate", "reasons": []}],
    }
