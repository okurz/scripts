"""Tests for src-review: queue selection, snapshots, the rule table and corpus replay."""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

import gitea_client

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "test" / "fixtures" / "src-review"
REPO = "perl/perl-Data-Dump"
HEAD = "8da76560fcdc00ace1685d496cf41a13126a1cf2ad42dd8074b70d5934440c80"
BUILD_URL = "https://build.opensuse.org/project/show/home:autogits_obs_staging_bot:perl:PR:1269"
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
SETTLED = datetime(2026, 11, 26, 18, 36, 7, tzinfo=UTC)
SEPARATOR = "+" + "-" * 67
SOURCE0 = "+Source0:        https://cpan.metacpan.org/authors/id/G/GA/GARU/%{cpan_name}-%{cpan_version}.tar.gz"
OBS_PROJECT = "home:autogits_obs_staging_bot:perl:PR:1269"
OBS_RESULTS = """ perl-Data-Dump
 .  15.6 x86_64 (published)
 .  openSUSE_Tumbleweed x86_64 (published)
    SLE_15_SP7 x86_64 (scheduled)

 Legend:
  . succeeded
"""
OBS_RESULTS_BLOCKED = """ perl-Data-Dump
 .  15.6 x86_64 (published)
 b  openSUSE_Tumbleweed x86_64 (blocked)
"""


@pytest.fixture
def sut(load_script):
    return load_script("src-review")


@pytest.fixture
def good(sut) -> dict:
    """Return the recorded Data-Dump pull request, which passes every rule."""
    return next(pull for pull in sut.load_pulls(CORPUS) if pull["repo"] == REPO)


def decide(sut, pull, *, ctx: dict | None = None, **policy: Any) -> Any:
    return sut.decide(pull, sut.Policy(**policy), sut.Context(**({"now": NOW} | (ctx or {}))))


def stale_comments(pull: dict) -> dict:
    """Return the pull's comments with the build comment aged past the head commit."""
    return {
        "comments": [
            {**comment, "created_at": "2026-11-20T00:00:00Z"}
            for comment in pull["comments"]
            if "successful" in comment["body"]
        ]
    }


def obs_build(pull: dict, *, results: str = OBS_RESULTS, sha: str = "") -> dict:
    """Return the OBS evidence a snapshot records for the pull's build project."""
    head = sha or pull["meta"]["head_sha"]
    meta = f'<package name="x"><scmsync>https://src.opensuse.org/x#{head}</scmsync></package>'
    return {"project": OBS_PROJECT, "meta": meta, "results": results}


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


def register_pull(fake_httpx, *, number: int = 1, meta: dict | None = None, repo: str = REPO) -> None:
    path = f"/api/v1/repos/{repo}"
    commits = [
        {
            "sha": "8da7656",
            "created": "2026-11-24T15:53:50Z",
            "commit": {"message": "update\n", "author": {"name": "Tina Müller", "email": "timueller+perl@suse.de"}},
        }
    ]
    fake_httpx.on(f"{path}/pulls/{number}", json_body=meta or gitea_pull())
    fake_httpx.on(f"{path}/pulls/{number}/commits", json_body=commits)
    fake_httpx.on(f"{path}/issues/{number}/comments", json_body=[])
    fake_httpx.on(f"{path}/pulls/{number}/reviews", json_body=[])
    fake_httpx.on(f"{path}/pulls/{number}/files", json_body=[])
    fake_httpx.on(f"{path}/pulls/{number}.diff", text="diff --git a/x b/x\n")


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


ANSI = re.compile(r"\x1b\[[0-9;]*m")


def unstyled(text: str) -> str:
    """Return the text without the styling a rich console adds on a color terminal."""
    return ANSI.sub("", text)


@pytest.mark.parametrize("label", ["perl-Data-Dump!1", "perl/perl-Data-Dump", "perl/perl-Data-Dump!x", "!1", ""])
def test_parse_label_rejects_anything_else(sut, label, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    result = CliRunner().invoke(sut.app, ["--dry-run", "--only", label])

    assert result.exit_code == 2
    assert "--only expects owner/repo!number" in unstyled(result.output)


def test_a_bad_only_label_fails_before_the_token_is_read(sut, mocker, monkeypatch):
    monkeypatch.setenv("COLUMNS", "200")
    load_token = mocker.patch.object(sut, "load_token", side_effect=AssertionError("token read"))

    result = CliRunner().invoke(sut.app, ["--dry-run", "--only", "perl-Data-Dump!1"])

    assert result.exit_code == 2
    assert "--only expects owner/repo!number" in unstyled(result.output)
    load_token.assert_not_called()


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


def test_rows_from_pulls_reports_skips_merges_and_drops_drafts(sut, good):
    draft = {"repo": REPO, "number": 2, "meta": {**good["meta"]}, "files": good["files"], "diff": good["diff"]}
    draft["meta"].update(title="Automatic update to a draft", draft=True)
    wip = {"repo": REPO, "number": 3, "meta": {**good["meta"], "title": "WIP: Automatic update"}}

    rows = sut.rows_from_pulls([good, draft, wip], sut.Policy(), sut.Context(now=NOW))

    assert [row.action for row in rows] == ["merge", "skip"]
    assert [row.as_dict()["pull"] for row in rows] == [f"{REPO}!1", f"{REPO}!3"]
    assert rows[1].reasons == ("skipped: WIP",)


def test_reduce_meta_keeps_the_facts_and_tolerates_a_deleted_fork(sut):
    reduced = sut.reduce_meta(gitea_pull(body=None, head={"sha": "8da7656", "ref": "autoupdate", "repo": None}))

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
        f"/api/v1/repos/{REPO}/issues/1/comments",
        json_body=[{"user": {"login": "bot"}, "body": None, "created_at": "2026-11-24T15:54:00Z"}],
    )
    fake_httpx.on(
        f"/api/v1/repos/{REPO}/pulls/1/reviews",
        json_body=[{"user": {"login": "okurz"}, "state": "CHANGES_REQUESTED", "commit_id": None, "dismissed": True}],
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
    assert pull["meta"] == sut.reduce_meta(meta)
    assert pull["commits"] == [
        {
            "sha": "8da7656",
            "created": "2026-11-24T15:53:50Z",
            "message": "update\n",
            "author_name": "Tina Müller",
            "author_email": "timueller+perl@suse.de",
        }
    ]
    assert pull["comments"] == [{"author": "bot", "body": "", "created_at": "2026-11-24T15:54:00Z"}]
    assert pull["reviews"] == [
        {"author": "okurz", "state": "CHANGES_REQUESTED", "commit_id": "", "dismissed": True, "submitted_at": ""}
    ]
    assert pull["files"] == [{"filename": "perl-Data-Dump.spec", "status": "changed", "additions": 0, "deletions": 0}]
    assert pull["diff"] == "diff --git a/x b/x\n"


def test_snapshot_pull_reads_the_obs_project_when_the_comment_is_stale(sut, fake_httpx, fake_subprocess):
    fake_subprocess.on(["osc", "meta", "pkg"], stdout=f"<scmsync>https://src.opensuse.org/x#{HEAD}</scmsync>")
    fake_subprocess.on(["osc", "results"], stdout=OBS_RESULTS)
    register_pull(fake_httpx)
    fake_httpx.on(
        f"/api/v1/repos/{REPO}/issues/1/comments",
        json_body=[
            {
                "user": {"login": "autogits_obs_staging_bot"},
                "body": f"Build successful, for more information go in {BUILD_URL}.",
                "created_at": "2026-11-20T10:00:00Z",
            }
        ],
    )

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        pull = sut.snapshot_pull(client, sut.PullRef(repo=REPO, number=1))

    assert pull["build"] == {
        "project": OBS_PROJECT,
        "meta": f"<scmsync>https://src.opensuse.org/x#{HEAD}</scmsync>",
        "results": OBS_RESULTS,
    }
    assert fake_subprocess.commands(["osc"]) == [
        ["osc", "meta", "pkg", OBS_PROJECT, "perl-Data-Dump"],
        ["osc", "results", OBS_PROJECT],
    ]


def test_snapshot_pull_skips_obs_when_the_comment_is_newer_than_the_head(sut, fake_httpx, fake_subprocess):
    register_pull(fake_httpx)
    fake_httpx.on(
        f"/api/v1/repos/{REPO}/issues/1/comments",
        json_body=[
            {
                "user": {"login": "autogits_obs_staging_bot"},
                "body": f"Build successful, for more information go in {BUILD_URL}.",
                "created_at": "2026-11-24T15:54:00Z",
            }
        ],
    )

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        pull = sut.snapshot_pull(client, sut.PullRef(repo=REPO, number=1))

    assert "build" not in pull
    assert fake_subprocess.commands(["osc"]) == []


def test_snapshot_pull_skips_obs_when_the_head_commit_is_missing(sut, fake_httpx, fake_subprocess):
    register_pull(fake_httpx)
    fake_httpx.on(f"/api/v1/repos/{REPO}/pulls/1/commits", json_body=[])
    fake_httpx.on(
        f"/api/v1/repos/{REPO}/issues/1/comments",
        json_body=[
            {
                "user": {"login": "autogits_obs_staging_bot"},
                "body": f"Build successful, for more information go in {BUILD_URL}.",
                "created_at": "2026-11-20T10:00:00Z",
            }
        ],
    )

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        pull = sut.snapshot_pull(client, sut.PullRef(repo=REPO, number=1))

    assert "build" not in pull
    assert fake_subprocess.commands(["osc"]) == []


def test_obs_build_evidence_without_a_project_link_is_empty(sut):
    pull = {"meta": {"repo_name": "perl-Data-Dump"}, "comments": []}

    assert sut.obs_build_evidence(pull) == {}


def test_record_pull_writes_the_snapshot_and_its_raw_diff(sut, good, tmp_path):
    sut.record_pull(tmp_path, good)

    assert json.loads((tmp_path / REPO / "1.json").read_text()) == {
        key: value for key, value in good.items() if key != "diff"
    }
    assert (tmp_path / REPO / "1.diff").read_text() == good["diff"]


def test_load_pulls_reads_a_corpus_directory(sut, good, tmp_path):
    sut.record_pull(tmp_path, good)
    sut.record_pull(tmp_path, good | {"number": 2})

    pulls = sut.load_pulls(tmp_path)

    assert [pull["number"] for pull in pulls] == [1, 2]
    assert pulls[0]["diff"] == good["diff"]


def test_load_pulls_reads_a_bundle_file(sut, good, tmp_path):
    bundle = tmp_path / "snapshot.json"
    bundle.write_text(json.dumps({"pulls": [good]}))

    assert sut.load_pulls(bundle)[0]["number"] == 1


def test_parse_diff_rejects_an_unparsable_file_header(sut):
    with pytest.raises(sut.UnparsableError, match="unparsable file header"):
        sut.parse_diff('diff --git a/x b/x\ndiff --git "a/x y" "b/x y"\n')


def test_spec_value_reports_a_missing_line(sut, good):
    good["diff"] = good["diff"].replace("+Version:        1.280.0", "+Release:        1")

    with pytest.raises(sut.UnparsableError, match="expected one added version line, found 0"):
        sut.spec_value(good, "version")


def test_build_url_without_a_build_comment_is_empty(sut, good):
    good["comments"] = []

    assert not sut.build_url(good)


def test_build_url_without_a_success_is_empty(sut, good):
    good["comments"] = [comment for comment in good["comments"] if "failed" in comment["body"]]

    assert not sut.build_url(good)


def test_build_url_without_a_project_link_is_empty(sut, good):
    good["comments"] = [{"author": "bot", "body": "Build successful\n", "created_at": "2026-11-24T17:00:00Z"}]

    assert not sut.build_url(good)


@pytest.mark.parametrize(
    ("cpan_version", "expected"),
    [("1.28", "1.280.0"), ("20261128.001", "20261128.1.0"), ("0.035", "0.35.0"), ("7.009", "7.9.0")],
)
def test_normalize_cpan_version_pins_the_cpanspec_forms(sut, cpan_version, expected):
    assert sut.normalize_cpan_version(cpan_version) == expected


def test_normalize_cpan_version_reports_a_perl_failure(sut, fake_subprocess):
    fake_subprocess.on(["perl", "-Mversion"], stderr="boom", returncode=1)

    with pytest.raises(sut.UnparsableError, match=r"cannot normalize 1.28: boom"):
        sut.normalize_cpan_version("1.28")


def test_normalize_cpan_version_reports_a_missing_perl(sut, mocker):
    mocker.patch.object(sut.subprocess, "run", side_effect=FileNotFoundError)

    with pytest.raises(sut.UnparsableError, match=r"cannot normalize 1.28: perl is not installed"):
        sut.normalize_cpan_version("1.28")


def test_obs_read_is_empty_without_osc(sut, mocker):
    mocker.patch.object(sut.subprocess, "run", side_effect=FileNotFoundError)

    assert not sut.obs_read("results", "home:okurz:perl-Foo")


def test_normalize_cpan_version_is_one_shell_seam(sut, fake_subprocess):
    fake_subprocess.on(["perl", "-Mversion"], stdout="v1.280.0\n")

    sut.normalize_cpan_version("1.28")

    assert fake_subprocess.commands(["perl"]) == [
        ["perl", "-Mversion", "-e", "print version->parse($ARGV[0])->normal", "1.28"]
    ]


def test_head_commit_picks_the_head_of_several_commits(sut, good):
    good["commits"].insert(0, {**good["commits"][0], "sha": "earlier"})

    assert sut.head_commit(good)["sha"] == HEAD


def test_replay_judges_a_merged_pull_request_as_if_it_were_open(sut, good):
    good["meta"]["merged"] = True

    live = decide(sut, good)
    replayed = sut.decide(good, sut.Policy(), sut.Context(now=NOW), replay=True)

    assert live.reasons == ("G4 state: already merged",)
    assert (replayed.action, replayed.reasons) == ("merge", ())


def test_facts_carry_the_approval_inputs(sut, good):
    decision = decide(sut, good)

    assert decision.facts == {
        "head_sha": HEAD,
        "build_url": BUILD_URL,
        "version": "1.280.0",
        "cpan_version": "1.28",
    }


RULE_CASES: list[dict[str, Any]] = [
    {"id": "a green trivial update merges", "mutate": lambda _pull: None},
    {
        "id": "G1 refuses an author outside the bot allowlist",
        "mutate": lambda pull: pull["meta"].update(author="tinita"),
        "expected": "G1 author: tinita is not an update bot",
    },
    {
        "id": "G2 refuses a third changed file",
        "mutate": lambda pull: pull["files"].append({
            "filename": "README",
            "status": "changed",
            "additions": 1,
            "deletions": 0,
        }),
        "expected": "G2 files: changed files are ['README', 'perl-Data-Dump.changes', 'perl-Data-Dump.spec']",
    },
    {
        "id": "G2 refuses a renamed tarball instead of a removed one",
        "mutate": lambda pull: next(f for f in pull["files"] if f["status"] == "deleted").update(status="renamed"),
        "expected": "G2 files: expected one removed and one added tarball",
    },
    {
        "id": "G2 refuses a replaced file that is not a tarball",
        "mutate": lambda pull: next(f for f in pull["files"] if f["status"] == "deleted").update(
            filename="Data-Dump-1.25.tgz"
        ),
        "expected": "G2 files: the replaced file is not a tarball",
    },
    {
        "id": "G3 needs a build comment",
        "mutate": lambda pull: pull.update(comments=[]),
        "expected": "G3 build: no build comment",
    },
    {
        "id": "G3 refuses a failed build",
        "mutate": lambda pull: pull.update(comments=[c for c in pull["comments"] if "failed" in c["body"]]),
        "expected": "G3 build: the newest build comment reports a failure",
    },
    {
        "id": "G3 refuses an old comment without OBS evidence",
        "mutate": lambda pull: pull.update(**stale_comments(pull)),
        "expected": "G3 build: no OBS build evidence recorded",
    },
    {
        "id": "G3 accepts an old comment when OBS builds this head everywhere",
        "mutate": lambda pull: pull.update(**stale_comments(pull), build=obs_build(pull)),
    },
    {
        "id": "G3 refuses a project whose build is still blocked",
        "mutate": lambda pull: pull.update(**stale_comments(pull), build=obs_build(pull, results=OBS_RESULTS_BLOCKED)),
        "expected": f"G3 build: {OBS_PROJECT} is blocked for openSUSE_Tumbleweed x86_64",
    },
    {
        "id": "G3 refuses a project that builds another head",
        "mutate": lambda pull: pull.update(**stale_comments(pull), build=obs_build(pull, sha="deadbeef")),
        "expected": f"G3 build: {OBS_PROJECT} does not build the head",
    },
    {
        "id": "G3 refuses a project without a build result",
        "mutate": lambda pull: pull.update(**stale_comments(pull), build=obs_build(pull, results="")),
        "expected": f"G3 build: {OBS_PROJECT} reports no build result",
    },
    {
        "id": "G3 escalates a snapshot without the head commit",
        "mutate": lambda pull: pull.update(commits=[]),
        "expected": f"G3 build: no commit for head {HEAD}",
    },
    {
        "id": "G4 refuses a merged pull request",
        "mutate": lambda pull: pull["meta"].update(merged=True),
        "expected": "G4 state: already merged",
    },
    {
        "id": "G4 refuses a conflict",
        "mutate": lambda pull: pull["meta"].update(mergeable=False),
        "expected": "G4 state: not mergeable",
    },
    {
        "id": "G4 refuses a draft",
        "mutate": lambda pull: pull["meta"].update(draft=True),
        "expected": "G4 state: draft",
    },
    {
        "id": "G4 refuses a base outside the default branch",
        "mutate": lambda pull: pull["meta"].update(base_ref="Factory"),
        "expected": "G4 state: base is Factory, not main",
    },
    {
        "id": "G4 refuses my standing objection on this head",
        "mutate": lambda pull: pull["reviews"].append({
            "author": "okurz",
            "state": "CHANGES_REQUESTED",
            "commit_id": HEAD,
            "dismissed": False,
            "submitted_at": "",
        }),
        "expected": "G4 state: my CHANGES_REQUESTED stands",
    },
    {
        "id": "G4 ignores my dismissed objection",
        "mutate": lambda pull: pull["reviews"].append({
            "author": "okurz",
            "state": "CHANGES_REQUESTED",
            "commit_id": HEAD,
            "dismissed": True,
            "submitted_at": "",
        }),
    },
    {
        "id": "G4 ignores my objection on an older head",
        "mutate": lambda pull: pull["reviews"].append({
            "author": "okurz",
            "state": "CHANGES_REQUESTED",
            "commit_id": "deadbeef",
            "dismissed": False,
            "submitted_at": "",
        }),
    },
    {
        "id": "G5 refuses a version that is not the normalized cpan_version",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("+Version:        1.280.0", "+Version:        1.290.0")
        ),
        "expected": "G5 version: Version 1.290.0 is not the normalized 1.28 (1.280.0)",
    },
    {
        "id": "G5 refuses a tarball of another version",
        "mutate": lambda pull: next(f for f in pull["files"] if f["status"] == "added").update(
            filename="Data-Dump-1.29.tar.gz"
        ),
        "expected": "G5 version: the added tarball does not carry 1.28",
    },
    {
        "id": "G5 escalates a diff without the spec",
        "mutate": lambda pull: pull.update(diff=""),
        "expected": "G5 version: no diff section for perl-Data-Dump.spec",
    },
    {
        "id": "G6 accepts an added build dependency",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace(
                "+Provides:       perl(Data::Dump) = %{version}",
                "+BuildRequires:  perl(Module::CoreList) >= 5.20260120\n+Provides:       perl(Data::Dump) = %{version}",
            )
        ),
    },
    {
        "id": "G6 accepts a removed runtime dependency",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace(
                "+Provides:       perl(Data::Dump) = %{version}",
                "-Requires:       perl(autovivification)\n+Provides:       perl(Data::Dump) = %{version}",
            )
        ),
    },
    {
        "id": "G6 accepts an added perl package dependency",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace(
                "+Provides:       perl(Data::Dump) = %{version}",
                "+Requires:       perl-Math-BigInt >= 1.999701\n+Provides:       perl(Data::Dump) = %{version}",
            )
        ),
    },
    {
        "id": "G6 refuses a dependency that is not a perl module",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace(
                "+Provides:       perl(Data::Dump) = %{version}",
                "+BuildRequires:  gcc\n+Provides:       perl(Data::Dump) = %{version}",
            )
        ),
        "expected": "G6 spec delta: unexpected build_requires value gcc",
    },
    {
        "id": "G6 refuses another macro",
        "mutate": lambda pull: pull.update(diff=pull["diff"].replace("+%autosetup", "+%make_build\n+%autosetup")),
        "expected": "G6 spec delta: unexpected spec macro %make_build",
    },
    {
        "id": "G6 refuses another comment",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("+# 1.28 -> normalize", "+# Upstream: someone\n+# 1.28")
        ),
        "expected": "G6 spec delta: unexpected spec comment # Upstream: someone",
    },
    {
        "id": "G6 refuses a version that is added without the old one",
        "mutate": lambda pull: pull.update(diff=pull["diff"].replace("-Version:        1.25\n", "")),
        "expected": "G6 spec delta: version has 1 added and 0 removed lines",
    },
    {
        "id": "G5 refuses a second added version line",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("+Version:        1.280.0", "+Version:        1.280.0\n+Version:        1.290.0")
        ),
        "expected": "G5 version: expected one added version line, found 2",
    },
    {
        "id": "G6 refuses a second added normalize comment",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace(
                "+# 1.28 -> normalize -> 1.280.0", "+# 1.28 -> normalize -> 1.280.0\n+# 1.28 -> normalize -> 1.280.0"
            )
        ),
        "expected": "G6 spec delta: normalize changed on more than one line",
    },
    {
        "id": "G6 refuses a second added Source0 line",
        "mutate": lambda pull: pull.update(diff=pull["diff"].replace(SOURCE0, f"{SOURCE0}\n{SOURCE0}")),
        "expected": "G6 spec delta: source0 changed on more than one line",
    },
    {
        "id": "G6 refuses a summary that moved and changed",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("+Summary:        Pretty printing", "+Summary:        Pretty dumping")
        ),
        "expected": "G6 spec delta: Summary moved with different text",
    },
    {
        "id": "G6 refuses a source change that is not the version token flip",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("%{cpan_name}-%{cpan_version}.tar.gz", "%{cpan_name}-%{cpan_version}.tar.xz")
        ),
        "expected": "G6 spec delta: Source0 change is not the %{version} -> %{cpan_version} token flip",
    },
    {
        "id": "G6 refuses the undefine without its provides block",
        "mutate": lambda pull: pull.update(
            diff="\n".join(line for line in pull["diff"].splitlines() if not line.startswith("+Provides:"))
        ),
        "expected": "G6 spec delta: %undefine __perllib_provides without a Provides change",
    },
    {
        "id": "G6 allows a description text change",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("+%autosetup", "+A new description paragraph.\n+%autosetup")
        ),
    },
    {
        "id": "G6 allows a description line that names a namespace",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("+%autosetup", "+XML::Parser is a Perl module.\n+%autosetup")
        ),
    },
    {
        "id": "G6 allows a description line that ends in a colon",
        "mutate": lambda pull: pull.update(diff=pull["diff"].replace("+%autosetup", "+operation:\n+%autosetup")),
    },
    {
        "id": "G7 refuses a removed changes line",
        "mutate": lambda pull: pull.update(diff=pull["diff"].replace(SEPARATOR, "-an old entry line\n" + SEPARATOR)),
        "expected": "G7 changes delta: the top entry lost lines",
    },
    {
        "id": "G7 refuses a changes edit below the top",
        "mutate": lambda pull: pull.update(diff=pull["diff"].replace("@@ -1,3 +1,24 @@", "@@ -5,3 +5,24 @@")),
        "expected": "G7 changes delta: the entry is not added at the top",
    },
    {
        "id": "G7 refuses an entry without the separator",
        "mutate": lambda pull: pull.update(diff=pull["diff"].replace(SEPARATOR, "+Tue Nov 24 15:53:50 UTC 2026")),
        "expected": "G7 changes delta: the entry does not start with the separator",
    },
    {
        "id": "G7 refuses a header outside the date format",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("Tue Nov 24 15:53:50 UTC 2026 - Tina", "Tue Nov 24 2026 - Tina")
        ),
        "expected": (
            "G7 changes delta: the header 'Tue Nov 24 2026 - Tina Müller <timueller+perl@suse.de>' is not"
            " '<Weekday> <Mon> <d> <HH:MM:SS> UTC <YYYY> - <name> <email>'"
        ),
    },
    {
        "id": "G7 refuses a header of another author",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("timueller+perl@suse.de>", "someone@example.com>")
        ),
        "expected": "G7 changes delta: the header does not name the commit author",
    },
    {
        "id": "G7 refuses an entry without the update line",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("+- updated to 1.280.0 (1.28)", "+- updated to 1.28")
        ),
        "expected": "G7 changes delta: the body lacks '- updated to 1.280.0 (1.28)'",
    },
    {
        "id": "G7 escalates a diff without the changes file",
        "mutate": lambda pull: pull.update(diff=pull["diff"].replace("perl-Data-Dump.changes", "other.changes")),
        "expected": "G7 changes delta: no diff section for perl-Data-Dump.changes",
    },
    {
        "id": "G8 refuses an unchecked CHECK hint",
        "mutate": lambda pull: pull["meta"].update(body="Hints:\r\n- [ ] CHECK: Could not detect license\r\n"),
        "expected": "G8 hints: unchecked hint CHECK: Could not detect license",
    },
    {
        "id": "G8 allows a checked CHECK hint",
        "mutate": lambda pull: pull["meta"].update(body="Hints:\r\n- [x] CHECK: Could not detect license\r\n"),
    },
    {
        "id": "G9 refuses an org outside --merge-orgs",
        "mutate": lambda _pull: None,
        "policy": {"merge_orgs": frozenset({"devel"})},
        "expected": "G9 caps: perl is not in --merge-orgs",
    },
    {
        "id": "G9 refuses a diff above the line cap",
        "mutate": lambda _pull: None,
        "policy": {"max_diff_lines": 10},
        "expected": "G9 caps: 46 changed lines exceed 10",
    },
    {
        "id": "G9 refuses a run above the merge cap",
        "mutate": lambda _pull: None,
        "ctx": {"merges_this_run": 10},
        "expected": "G9 caps: --limit of 10 merges per run reached",
    },
    {
        "id": "G9 refuses a day above the daily cap",
        "mutate": lambda _pull: None,
        "policy": {"max_merges_per_day": 3},
        "ctx": {"merges_today": 3},
        "expected": "G9 caps: 3 merges per day reached",
    },
    {
        "id": "G10 refuses a pull request that just changed",
        "mutate": lambda _pull: None,
        "ctx": {"now": SETTLED},
        "expected": "G10 settle: idle for only 5 of 15 minutes",
    },
    {
        "id": "G11 refuses a package on the deny list",
        "mutate": lambda _pull: None,
        "policy": {"never": frozenset({"perl-Data-Dump"})},
        "expected": "G11 deny list: perl-Data-Dump is on the --never list",
    },
]


@pytest.mark.parametrize("case", RULE_CASES, ids=[case["id"] for case in RULE_CASES])
def test_rule_table(sut, good, case):
    case["mutate"](good)

    decision = decide(sut, good, ctx=case.get("ctx"), **case.get("policy", {}))

    if "expected" in case:
        assert (decision.action, decision.reasons) == ("escalate", (case["expected"],))
    else:
        assert (decision.action, decision.reasons) == ("merge", ())


def test_report_prints_one_line_per_row(sut, capsys):
    rows = [
        sut.Row(pull="perl/perl-File-Path!1", action="skip", reasons=("skipped: WIP",)),
        sut.Row("perl/a!2", "merge"),
    ]

    sut.report(rows, ["perl"], as_json=False)

    assert capsys.readouterr().out == "skip perl/perl-File-Path!1: skipped: WIP\nmerge perl/a!2\n"


def test_report_prints_json_with_the_orgs(sut, capsys):
    sut.report([sut.Row("perl/a!2", "merge", facts={"head_sha": "abc"})], ["perl", "devel"], as_json=True)

    assert json.loads(capsys.readouterr().out) == {
        "orgs": ["perl", "devel"],
        "rows": [{"pull": "perl/a!2", "action": "merge", "reasons": [], "facts": {"head_sha": "abc"}}],
    }


def merged_today(**overrides: Any) -> dict:
    """Return a ledger row stamped an hour after midnight UTC today, so the daily cap counts it."""
    midnight = datetime.now(tz=UTC).replace(hour=1, minute=0, second=0, microsecond=0)
    return merge_state(merged_at=midnight.isoformat(), **overrides)


def test_cli_dry_run_reports_the_daily_cap_from_the_ledger(sut, good, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    mocker.patch.object(sut, "fetch_pulls", return_value=[good])
    ledger = tmp_path / "decisions.jsonl"
    ledger.write_text("\n".join(json.dumps(merged_today(pull=number)) for number in (2, 3, 4)) + "\n")

    result = CliRunner().invoke(sut.app, ["--dry-run", "--ledger", str(ledger), "--max-merges-per-day", "3"])

    assert result.exit_code == 0
    assert result.output == f"escalate {REPO}!1: G9 caps: 3 merges per day reached\n"


def test_cli_dry_run_writes_no_ledger_row(sut, good, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    mocker.patch.object(sut, "fetch_pulls", return_value=[good])
    ledger = tmp_path / "decisions.jsonl"

    result = CliRunner().invoke(sut.app, ["--dry-run", "--ledger", str(ledger)])

    assert result.exit_code == 0
    assert not ledger.exists()


def test_cli_refuses_to_run_without_a_mode(sut):
    result = CliRunner().invoke(sut.app, [])

    assert result.exit_code == 2
    assert "error: pass --dry-run, --approve, --merge or --check-token" in result.output


def test_cli_refuses_dry_run_together_with_approve(sut):
    result = CliRunner().invoke(sut.app, ["--dry-run", "--approve"])

    assert result.exit_code == 2
    assert "error: --dry-run cannot be combined with --approve or --merge" in result.output


def test_cli_refuses_approve_on_a_replay(sut, tmp_path):
    result = CliRunner().invoke(sut.app, ["--approve", "--input", str(tmp_path)])

    assert result.exit_code == 2
    assert "error: --input replays without a client" in result.output


def test_cli_refuses_filters_together_with_input(sut, tmp_path):
    result = CliRunner().invoke(sut.app, ["--dry-run", "--input", str(tmp_path), "--orgs", "perl"])

    assert result.exit_code == 2
    assert "error: --input replays what was recorded" in result.output


def test_cli_replays_the_committed_corpus(sut):
    result = CliRunner().invoke(sut.app, ["--dry-run", "--input", str(CORPUS)])

    assert result.exit_code == 0
    assert result.output.splitlines() == [
        "merge perl/perl-Business-ISBN-Data!36",
        "merge perl/perl-Data-Dump!1",
        "merge perl/perl-Event!1",
        "skip perl/perl-File-Path!1: skipped: WIP",
        "escalate perl/perl-JSON-Schema-Tiny!3: G3 build: home:autogits_obs_staging_bot:perl:PR:1288 is blocked for 15.6 x86_64",
        "merge perl/perl-MIME-tools!4",
        "merge perl/perl-Sereal-Decoder!8",
        "skip perl/perl-Sereal-Encoder!7: skipped: WIP",
        "merge perl/perl-Statistics-CaseResampling!3",
    ]


def test_cli_replays_with_the_policy_and_json(sut):
    result = CliRunner().invoke(sut.app, ["--dry-run", "--input", str(CORPUS), "--json", "--never", "perl-Event"])

    rows = {row["pull"]: row for row in json.loads(result.output)["rows"]}

    assert json.loads(result.output)["orgs"] == ["perl"]
    assert rows["perl/perl-Event!1"]["action"] == "escalate"
    assert rows["perl/perl-Event!1"]["reasons"] == ["G11 deny list: perl-Event is on the --never list"]
    assert rows["perl/perl-Data-Dump!1"]["facts"]["build_url"] == BUILD_URL


def test_cli_snapshots_the_named_pull_requests_and_records_them(sut, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    register_pull(fake_httpx)

    result = CliRunner().invoke(
        sut.app,
        ["--dry-run", "--only", f"{REPO}!1", "--record", str(tmp_path), "--ledger", str(tmp_path / "ledger.jsonl")],
    )

    assert result.exit_code == 0
    assert result.output == f"escalate {REPO}!1: G2 files: changed files are []\n"
    assert json.loads((tmp_path / REPO / "1.json").read_text())["repo"] == REPO


def test_cli_snapshots_the_search_queue(sut, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    register_pull(fake_httpx)
    fake_httpx.on("/api/v1/repos/issues/search", json_body=[{"repository": {"full_name": REPO}, "number": 1}])

    result = CliRunner().invoke(sut.app, ["--dry-run", "--json", "--ledger", str(tmp_path / "ledger.jsonl")])

    assert result.exit_code == 0
    assert json.loads(result.output)["rows"] == [
        {
            "pull": f"{REPO}!1",
            "action": "escalate",
            "reasons": ["G2 files: changed files are []"],
            "facts": {"head_sha": "8da7656", "build_url": "", "version": "", "cpan_version": ""},
        }
    ]


REVIEWS = f"/api/v1/repos/{REPO}/pulls/1/reviews"
MERGE = f"/api/v1/repos/{REPO}/pulls/1/merge"
PULL = f"/api/v1/repos/{REPO}/pulls/1"


def last_state(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8").splitlines()[-1])


def merge_decision(sut, good) -> Any:
    decision = sut.decide(good, sut.Policy(), sut.Context(now=NOW))

    assert decision.action == "merge"
    return decision


def make_run(sut, client, tmp_path, *, merge: bool = True, ledger: dict | None = None, **policy: Any) -> Any:
    return sut.Run(
        client=client,
        policy=sut.Policy(**policy),
        ledger_path=tmp_path / "decisions.jsonl",
        ledger={} if ledger is None else ledger,
        now=NOW,
        approve=True,
        merge=merge,
    )


def register_approval(fake_httpx, head: str, *, visible: bool = True, status_code: int = 200) -> None:
    fake_httpx.on(REVIEWS, json_body={"id": 7}, status_code=status_code, method="POST")
    reviews = [{"user": {"login": "okurz"}, "state": "APPROVED", "commit_id": head}] if visible else []
    fake_httpx.on(REVIEWS, json_body=reviews, method="GET")


def register_merge(
    fake_httpx, head: str, *, status_code: int = 200, merged: bool = True, new_head: str | None = None
) -> None:
    fake_httpx.on(MERGE, json_body={"merged": merged}, status_code=status_code, method="POST")
    fake_httpx.on(PULL, json_body={"merged": merged, "head": {"sha": new_head or head}}, method="GET")


def merge_state(*, head: str = HEAD, **overrides: Any) -> dict:
    state = {
        "repo": REPO,
        "pull": 1,
        "head_sha": head,
        "package": "perl-Data-Dump",
        "merged_at": NOW.isoformat(),
        "merged_sha": head,
    }
    state.update(overrides)
    return state


def test_approval_body_names_the_marker_and_the_passed_rules(sut):
    facts = {"head_sha": HEAD, "build_url": BUILD_URL, "version": "1.280.0", "cpan_version": "1.28"}

    body = sut.approval_body(f"{REPO}!1", facts)

    assert body.splitlines()[0] == (
        f"Automated trivial-update approval by src-review — rules G1-G11 passed, build {BUILD_URL}."
    )
    assert "- version: 1.280.0 (cpan version 1.28)" in body
    assert f"- pull request: {REPO}!1 at {HEAD}" in body
    assert body.splitlines()[-1] == f"- rules passed: {', '.join(name for name, _rule in sut.RULES)}"


def test_apply_posts_the_approval_then_the_merge_and_records_the_ledger(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)
    register_merge(fake_httpx, head)

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = make_run(sut, client, tmp_path)
        outcome = run.apply(good, merge_decision(sut, good))

    assert (outcome.action, outcome.reasons) == ("merge", ())
    assert fake_httpx.paths() == [REVIEWS, REVIEWS, MERGE, PULL]
    approval, merge = fake_httpx.bodies("POST")
    assert approval["event"] == "APPROVED"
    assert approval["commit_id"] == head
    assert approval["body"].startswith("Automated trivial-update approval by src-review")
    assert merge == {"Do": "fast-forward-only", "head_commit_id": head, "delete_branch_after_merge": False}
    state = last_state(tmp_path / "decisions.jsonl")
    assert state["approved_at"] == NOW.isoformat()
    assert state["merged_at"] == NOW.isoformat()
    assert state["merged_sha"] == head
    assert state["package"] == "perl-Data-Dump"
    assert run.merged_now == 1
    assert run.merged(good) is True


def test_apply_approves_only_without_merging(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = make_run(sut, client, tmp_path, merge=False)
        outcome = run.apply(good, merge_decision(sut, good))

    assert (outcome.action, outcome.reasons) == ("approved", ())
    assert fake_httpx.paths() == [REVIEWS, REVIEWS]
    state = last_state(tmp_path / "decisions.jsonl")
    assert state["approved_at"] == NOW.isoformat()
    assert "merged_at" not in state


def test_apply_does_not_approve_twice_for_one_head(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    fake_httpx.on(REVIEWS, json_body=[], method="GET")
    register_merge(fake_httpx, head)
    ledger = {(REPO, 1, head): merge_state(head=head, approved_at=NOW.isoformat(), merged_at=None, merged_sha=None)}

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        make_run(sut, client, tmp_path, ledger=ledger).apply(good, merge_decision(sut, good))

    assert fake_httpx.bodies("POST") == [
        {"Do": "fast-forward-only", "head_commit_id": head, "delete_branch_after_merge": False}
    ]


def test_apply_escalates_an_approval_that_is_not_visible(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head, visible=False)

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        outcome = make_run(sut, client, tmp_path).apply(good, merge_decision(sut, good))

    assert outcome.reasons == ("apply: the approval is not visible on the head",)
    assert fake_httpx.paths() == [REVIEWS, REVIEWS]


def test_apply_escalates_a_throttled_approval(sut, good, fake_httpx, tmp_path, mocker):
    mocker.patch.object(gitea_client, "time", mocker.Mock())
    fake_httpx.on(REVIEWS, json_body={"message": "forbidden"}, status_code=403, method="POST")

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        outcome = make_run(sut, client, tmp_path).apply(good, merge_decision(sut, good))

    assert outcome.reasons == (f"apply: POST {REVIEWS}: still throttled after {gitea_client.MAX_RETRIES} attempts",)


def test_apply_escalates_a_rejected_merge_with_the_api_error(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)
    fake_httpx.on(MERGE, json_body={"message": "head out of date"}, status_code=405, method="POST")
    fake_httpx.on(PULL, json_body={"merged": False, "head": {"sha": head}}, method="GET")

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        outcome = make_run(sut, client, tmp_path).apply(good, merge_decision(sut, good))

    assert outcome.action == "escalate"
    assert outcome.reasons[0].startswith(f"apply: POST {MERGE} -> 405:")
    state = last_state(tmp_path / "decisions.jsonl")
    assert state["merge_attempts"] == 1
    assert "405" in state["error"]


def test_apply_verifies_the_re_read_shows_the_merge(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)
    register_merge(fake_httpx, head, merged=False)

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        outcome = make_run(sut, client, tmp_path).apply(good, merge_decision(sut, good))

    assert outcome.reasons == ("apply: the pull request is not merged after the merge call",)


def test_apply_verifies_the_head_did_not_move_during_the_merge(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)
    register_merge(fake_httpx, head, new_head="deadbeef")

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        outcome = make_run(sut, client, tmp_path).apply(good, merge_decision(sut, good))

    assert outcome.reasons == ("apply: the head moved to deadbeef during the merge",)


def test_apply_retries_a_failed_merge_once_for_the_same_head(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_merge(fake_httpx, head, status_code=405, merged=False)
    ledger = {(REPO, 1, head): merge_state(head=head, approved_at=NOW.isoformat(), merged_at=None, merge_attempts=1)}

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        outcome = make_run(sut, client, tmp_path, ledger=ledger).apply(good, merge_decision(sut, good))

    assert fake_httpx.bodies("POST") == [
        {"Do": "fast-forward-only", "head_commit_id": head, "delete_branch_after_merge": False}
    ]
    assert outcome.action == "escalate"
    assert last_state(tmp_path / "decisions.jsonl")["merge_attempts"] == 2


def test_apply_gives_up_after_two_merge_attempts(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    ledger = {
        (REPO, 1, head): merge_state(
            head=head, approved_at=NOW.isoformat(), merged_at=None, merge_attempts=2, error="405: still throttled"
        )
    }

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        outcome = make_run(sut, client, tmp_path, ledger=ledger).apply(good, merge_decision(sut, good))

    assert outcome.reasons == ("apply: giving up after 2 merge attempts: 405: still throttled",)
    assert fake_httpx.paths() == []


def test_apply_respects_the_daily_merge_cap(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)
    ledger = {
        (REPO, number, head): merge_state(head=head, pull=number, approved_at=NOW.isoformat()) for number in (2, 3, 4)
    }

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = make_run(sut, client, tmp_path, max_merges_per_day=3)
        run.ledger.update(ledger)
        outcome = run.apply(good, merge_decision(sut, good))

    assert outcome.reasons == ("apply: 3 merges per day reached",)
    assert MERGE not in fake_httpx.paths()


def test_apply_respects_the_run_merge_cap(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = make_run(sut, client, tmp_path)
        run.merged_now = 10
        outcome = run.apply(good, merge_decision(sut, good))

    assert outcome.reasons == ("apply: --limit of 10 merges per run reached",)


def test_ledger_round_trip_keeps_the_newest_row_and_counts_today(sut, tmp_path):
    path = tmp_path / "state" / "decisions.jsonl"
    yesterday = (NOW - timedelta(days=1)).isoformat()
    sut.append_ledger(path, merge_state(pull=1, merged_at=yesterday))
    sut.append_ledger(path, merge_state(pull=2))
    path.write_text(path.read_text() + "\n" + json.dumps(merge_state(pull=2, witness="picked-up")) + "\n")

    ledger = sut.load_ledger(path)

    assert sorted(state["pull"] for state in ledger.values()) == [1, 2]
    assert ledger[REPO, 2, HEAD]["witness"] == "picked-up"
    assert sut.merges_today(ledger, NOW) == 1


def test_load_ledger_without_a_file_is_empty(sut, tmp_path):
    assert sut.load_ledger(tmp_path / "absent.jsonl") == {}


@pytest.mark.parametrize(
    ("stdout", "returncode", "expected"),
    [
        (f"<scmsync>https://src.opensuse.org/perl/perl-Data-Dump#{HEAD}</scmsync>", 0, "picked-up"),
        ("<scmsync>https://src.opensuse.org/perl/perl-Data-Dump#deadbeef</scmsync>", 0, "unverified"),
        ("<package name='perl-Data-Dump'/>", 0, "unverified"),
        ("", 1, "unverified"),
    ],
)
def test_witness_verdict_reads_the_scmsync_of_one_package(sut, fake_subprocess, stdout, returncode, expected):
    fake_subprocess.on(["osc", "meta", "pkg"], stdout=stdout, returncode=returncode)

    assert sut.witness_verdict("perl-Data-Dump", HEAD) == expected
    assert fake_subprocess.commands(["osc"]) == [["osc", "meta", "pkg", "devel:languages:perl", "perl-Data-Dump"]]


def test_witness_due_records_the_verdict_of_a_merge_older_than_the_delay(sut, fake_subprocess, tmp_path):
    path = tmp_path / "decisions.jsonl"
    head = HEAD
    ledger = {(REPO, 1, head): merge_state(head=head, merged_at=(NOW - timedelta(minutes=31)).isoformat())}
    fake_subprocess.on(["osc", "meta", "pkg"], stdout=f"<scmsync>#{head}</scmsync>")

    witnessed = sut.witness_due(path, ledger, NOW)

    assert [state["witness"] for state in witnessed] == ["picked-up"]
    assert ledger[REPO, 1, head]["witness"] == "picked-up"
    assert json.loads(path.read_text())["witnessed_at"] == NOW.isoformat()


def test_witness_due_waits_for_the_delay_and_skips_witnessed_merges(sut, fake_subprocess, tmp_path):
    ledger = {
        (REPO, 1, HEAD): merge_state(head=HEAD, merged_at=(NOW - timedelta(minutes=5)).isoformat()),
        (REPO, 2, HEAD): merge_state(pull=2, head=HEAD, witness="picked-up"),
    }

    assert sut.witness_due(tmp_path / "decisions.jsonl", ledger, NOW) == []
    assert fake_subprocess.commands(["osc"]) == []


def test_digest_section_lists_every_action_and_the_witness(sut):
    rows = [
        sut.Row(f"{REPO}!1", "merge", facts={"version": "1.280.0", "build_url": BUILD_URL}),
        sut.Row("perl/a!2", "approved"),
        sut.Row("perl/b!3", "escalate", ("G6 spec delta: unexpected build_requires value gcc",)),
        sut.Row("perl/c!4", "skip", ("skipped: WIP",)),
        sut.Row("perl/d!5", "merge"),
    ]

    section = sut.digest_section(rows, [{"repo": "perl", "pull": 6, "witness": "picked-up"}], NOW)

    assert section.splitlines() == [
        "## 2026-11-30T12:00:00+00:00 src-review",
        "",
        f"- merge: {REPO}!1 1.280.0 — build {BUILD_URL}",
        "- merge: perl/d!5",
        "- approved: perl/a!2",
        "- escalate: perl/b!3 — G6 spec delta: unexpected build_requires value gcc",
        "- skip: perl/c!4 — skipped: WIP",
        "- witness: perl!6 picked-up",
    ]


def test_append_digest_creates_the_file_and_appends(sut, tmp_path):
    path = tmp_path / "cache" / "digest.md"

    sut.append_digest(path, "first\n")
    sut.append_digest(path, "second\n")

    assert path.read_text() == "first\nsecond\n"


def test_cli_merges_a_green_pull_and_records_ledger_and_digest(sut, good, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    mocker.patch.object(sut, "fetch_pulls", return_value=[good])
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)
    register_merge(fake_httpx, head)
    ledger, digest = tmp_path / "decisions.jsonl", tmp_path / "digest.md"

    result = CliRunner().invoke(sut.app, ["--merge", "--ledger", str(ledger), "--digest", "--digest-file", str(digest)])

    assert result.exit_code == 0
    assert result.output == f"merge {REPO}!1\n"
    assert last_state(ledger)["merged_sha"] == head
    assert digest.read_text().splitlines()[0].endswith("src-review")
    assert f"- merge: {REPO}!1 1.280.0 — build {BUILD_URL}" in digest.read_text()


def test_cli_fails_when_a_merge_it_attempted_fails(sut, good, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    mocker.patch.object(sut, "fetch_pulls", return_value=[good])
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)
    register_merge(fake_httpx, head, status_code=405, merged=False)

    result = CliRunner().invoke(sut.app, ["--merge", "--ledger", str(tmp_path / "decisions.jsonl")])

    assert result.exit_code == 1
    assert result.output.startswith(f"escalate {REPO}!1: apply: ")


def test_cli_is_a_noop_for_a_head_the_ledger_already_merged(sut, good, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    mocker.patch.object(sut, "fetch_pulls", return_value=[good])
    ledger = tmp_path / "decisions.jsonl"
    sut.append_ledger(ledger, merge_state(head=good["meta"]["head_sha"], approved_at=NOW.isoformat()))

    result = CliRunner().invoke(sut.app, ["--merge", "--ledger", str(ledger)])

    assert result.exit_code == 0
    assert not result.output
    assert fake_httpx.paths() == []


def test_cli_approves_only(sut, good, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    mocker.patch.object(sut, "fetch_pulls", return_value=[good])
    register_approval(fake_httpx, good["meta"]["head_sha"])

    result = CliRunner().invoke(sut.app, ["--approve", "--ledger", str(tmp_path / "decisions.jsonl")])

    assert result.exit_code == 0
    assert result.output == f"approved {REPO}!1\n"


def test_cli_check_token_reports_the_permissions(sut, good, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    mocker.patch.object(sut, "fetch_pulls", return_value=[good])
    fake_httpx.on("/api/v1/user", json_body={"login": "okurz"})
    fake_httpx.on(f"/api/v1/repos/{REPO}", json_body={"permissions": {"admin": False, "push": True, "pull": True}})

    result = CliRunner().invoke(sut.app, ["--check-token", "--ledger", str(tmp_path / "ledger.jsonl")])

    assert result.exit_code == 0
    assert "acting as okurz on https://src.opensuse.org" in result.output
    assert f"{REPO}: admin=False push=True pull=True" in result.output


def test_cli_check_token_fails_without_push(sut, good, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    mocker.patch.object(sut, "fetch_pulls", return_value=[good])
    fake_httpx.on("/api/v1/user", json_body={"login": "okurz"})
    fake_httpx.on(f"/api/v1/repos/{REPO}", json_body={"permissions": {"admin": False, "push": False, "pull": True}})

    result = CliRunner().invoke(sut.app, ["--check-token", "--ledger", str(tmp_path / "ledger.jsonl")])

    assert result.exit_code == 3
    assert "error: the token cannot push to 1 repo(s)" in result.output


def test_apply_refuses_a_head_that_moved_after_my_approval(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    ledger = {(REPO, 1, "earlier"): merge_state(head="earlier", approved_at=NOW.isoformat(), merged_at=None)}

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        outcome = make_run(sut, client, tmp_path, ledger=ledger).apply(good, merge_decision(sut, good))

    assert outcome.reasons == ("apply: the head moved after my approval of earlier",)
    assert fake_httpx.paths() == []
    assert last_state(tmp_path / "decisions.jsonl")["head_sha"] == head


def test_pending_pulls_refetches_approved_heads_that_are_missing_from_the_queue(sut, good, fake_httpx):
    register_pull(fake_httpx)
    head = good["meta"]["head_sha"]
    ledger = {
        (REPO, 1, head): merge_state(head=head, approved_at=NOW.isoformat(), merged_at=None),
        (REPO, 2, head): merge_state(pull=2, head=head, approved_at=NOW.isoformat()),
        (REPO, 3, head): merge_state(pull=3, head=head, approved_at=NOW.isoformat(), merged_at=None),
        (SUBMISSION_REPO, 70, head): {
            "repo": SUBMISSION_REPO,
            "pull": 70,
            "head_sha": head,
            "mode": "approve",
            "approved_at": NOW.isoformat(),
        },
    }

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        pending = sut.pending_pulls(client, ledger, [{"repo": REPO, "number": 3}])

    assert [pull["number"] for pull in pending] == [1]
    assert fake_httpx.paths()[0] == f"/api/v1/repos/{REPO}/pulls/1"


def test_cli_refetches_a_pending_approval_and_does_not_approve_it_again(sut, good, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    mocker.patch.object(sut, "fetch_pulls", return_value=[])
    mocker.patch.object(sut, "pending_pulls", return_value=[good])
    ledger = tmp_path / "decisions.jsonl"
    sut.append_ledger(ledger, merge_state(head=good["meta"]["head_sha"], approved_at=NOW.isoformat(), merged_at=None))

    result = CliRunner().invoke(sut.app, ["--approve", "--ledger", str(ledger)])

    assert result.exit_code == 0
    assert result.output == f"approved {REPO}!1\n"
    assert fake_httpx.paths() == []


def test_apply_accepts_a_merge_that_landed_despite_a_405(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    ledger = {(REPO, 1, head): merge_state(head=head, approved_at=NOW.isoformat(), merged_at=None)}
    fake_httpx.on(MERGE, json_body={"message": "The PR is already merged"}, status_code=405, method="POST")
    fake_httpx.on(PULL, json_body={"merged": True, "head": {"sha": head}}, method="GET")

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = make_run(sut, client, tmp_path, ledger=ledger)
        outcome = run.apply(good, merge_decision(sut, good))

    assert (outcome.action, outcome.reasons) == ("merge", ())
    assert run.merged_now == 1
    state = last_state(tmp_path / "decisions.jsonl")
    assert state["merged_sha"] == head
    assert "error" not in state


def test_apply_keeps_the_api_error_when_the_re_read_shows_no_merge(sut, good, fake_httpx, tmp_path):
    head = good["meta"]["head_sha"]
    register_approval(fake_httpx, head)
    fake_httpx.on(MERGE, json_body={"message": "head out of date"}, status_code=405, method="POST")
    fake_httpx.on(PULL, json_body={"merged": False, "head": {"sha": head}}, method="GET")

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        outcome = make_run(sut, client, tmp_path).apply(good, merge_decision(sut, good))

    assert outcome.reasons[0].startswith(f"apply: POST {MERGE} -> 405:")


SUBMISSION_REPO = "pool/openqa"
SUBMISSION_HEAD = "552bf8c2b2b1c0e4aeb3f9a4d4c1f2e3a4b5c6d7e8f90123456789abcdef0123"
SUB_BUILD = "https://build.opensuse.org/project/show/openSUSE:Backports:SLE-16.1:PullRequest:3891"
SUB_NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
SUBMISSION_REVIEWS = f"/api/v1/repos/{SUBMISSION_REPO}/pulls/70/reviews"


def submission_pull() -> dict:
    """Return a recorded pool submission that passes every S rule."""
    diff = (
        "diff --git a/openQA.changes b/openQA.changes\n"
        "--- a/openQA.changes\n"
        "+++ b/openQA.changes\n"
        "@@ -1,3 +1,6 @@\n"
        " -------------------------------------------------------------------\n"
        "+- Update to version 5.1796923440.c51cf5a6:\n"
        "diff --git a/openQA.obsinfo b/openQA.obsinfo\n"
        "--- a/openQA.obsinfo\n"
        "+++ b/openQA.obsinfo\n"
        "@@ -1,3 +1,3 @@\n"
        "+version: 5.1796923440.c51cf5a6\n"
        "+mtime: 1796923440"
    )
    return {
        "repo": SUBMISSION_REPO,
        "number": 70,
        "meta": {
            "title": "Update to 5.1796923440.c51cf5a6",
            "body": "Automatic submission via https://github.com/os-autoinst/os-autoinst-scripts/blob/master/os-autoinst-obs-auto-submit\n",
            "author": "os-autoinst-obs-workflow",
            "state": "open",
            "draft": False,
            "mergeable": True,
            "merged": False,
            "merged_at": None,
            "created_at": "2026-12-10T21:32:08+01:00",
            "updated_at": "2026-12-14T11:13:10+01:00",
            "additions": 15866,
            "deletions": 595,
            "changed_files": 228,
            "repo_name": "openQA",
            "default_branch": "master",
            "base_ref": "leap-16.1",
            "head_sha": SUBMISSION_HEAD,
            "head_ref": "leap-16.1",
            "head_repo": SUBMISSION_REPO,
        },
        "commits": [
            {
                "sha": SUBMISSION_HEAD,
                "created": "2026-12-10T20:24:17Z",
                "message": "update\n",
                "author_name": "Oliver Kurz",
                "author_email": "okurz@suse.com",
            }
        ],
        "comments": [
            {
                "author": "autogits_obs_staging_bot",
                "body": f"Build successful, for more information go in {SUB_BUILD}.",
                "created_at": "2026-12-14T11:13:10+01:00",
            },
            {"author": "oertel", "body": "merge ok", "created_at": "2026-12-14T18:33:16+01:00"},
        ],
        "reviews": [
            {
                "author": "legaldb",
                "state": "APPROVED",
                "commit_id": SUBMISSION_HEAD,
                "dismissed": False,
                "submitted_at": "2026-12-10T21:52:16+01:00",
            },
            {
                "author": "opensuse-review",
                "state": "APPROVED",
                "commit_id": SUBMISSION_HEAD,
                "dismissed": False,
                "submitted_at": "2026-12-14T18:33:16+01:00",
            },
        ],
        "files": [],
        "diff": diff,
    }


SUBMISSION_CASES: list[dict[str, Any]] = [
    {"id": "a green submission is approved"},
    {
        "id": "S1 refuses an author that is not the submission bot",
        "mutate": lambda pull: pull["meta"].update(author="tinita"),
        "expected": "S1 submitter: tinita is not the submission bot",
    },
    {
        "id": "S1 refuses a body without the auto submit link",
        "mutate": lambda pull: pull["meta"].update(body="please review"),
        "expected": "S1 submitter: the body does not link os-autoinst-obs-auto-submit",
    },
    {
        "id": "S2 refuses another base branch",
        "mutate": lambda pull: pull["meta"].update(base_ref="main"),
        "expected": "S2 state: base is main, not one of ['leap-16.0', 'leap-16.1']",
    },
    {
        "id": "S2 refuses a standing CHANGES_REQUESTED",
        "mutate": lambda pull: pull["reviews"].append({
            "author": "mstrigl",
            "state": "CHANGES_REQUESTED",
            "commit_id": SUBMISSION_HEAD,
            "dismissed": False,
            "submitted_at": "2026-12-15T10:00:00+01:00",
        }),
        "expected": "S2 state: a CHANGES_REQUESTED stands",
    },
    {
        "id": "S2 refuses an already merged submission",
        "mutate": lambda pull: pull["meta"].update(merged=True),
        "expected": "S2 state: already merged",
    },
    {
        "id": "S2 refuses a draft submission",
        "mutate": lambda pull: pull["meta"].update(draft=True),
        "expected": "S2 state: draft",
    },
    {
        "id": "S4 refuses a changes file without an update entry",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("+- Update to version 5.1796923440.c51cf5a6:", "+- fix a bug")
        ),
        "expected": "S4 version: the changes file has no 'Update to version' entry",
    },
    {
        "id": "S3 refuses a missing build comment",
        "mutate": lambda pull: pull.update(comments=[]),
        "expected": "S3 build: no build comment",
    },
    {
        "id": "S3 refuses a failed build",
        "mutate": lambda pull: pull["comments"][0].update(body=f"Build failed, see {SUB_BUILD}."),
        "expected": "S3 build: the newest build comment reports a failure",
    },
    {
        "id": "S4 refuses a version the obsinfo does not carry",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace("+version: 5.1796923440.c51cf5a6", "+version: 9.9")
        ),
        "expected": "S4 version: the obsinfo version 9.9 is not the newest changes version 5.1796923440.c51cf5a6",
    },
    {
        "id": "S4 escalates a diff without the changes file",
        "mutate": lambda pull: pull.update(diff=""),
        "expected": "S4 version: no diff section for openQA.changes",
    },
    {
        "id": "S5 refuses without the legal approval",
        "mutate": lambda pull: pull.update(reviews=pull["reviews"][1:]),
        "expected": "S5 legal: legaldb has not approved the head",
    },
    {
        "id": "S6 refuses a group review that is still requested",
        "mutate": lambda pull: pull["reviews"][1].update(state="REQUEST_REVIEW"),
        "expected": "S6 group review: opensuse-review has not approved the head",
    },
    {
        "id": "S7 escalates a human question newer than the head",
        "mutate": lambda pull: pull["comments"].append({
            "author": "mstrigl",
            "body": "os-autoinst src without version string\n",
            "created_at": "2026-12-15T10:00:00+01:00",
        }),
        "expected": "S7 questions: mstrigl asked: os-autoinst src without version string",
    },
    {
        "id": "S8 refuses beyond the approval cap",
        "policy": {"max_approvals": 0},
        "expected": "S8 caps: --max-approvals of 0 per run reached",
    },
    {
        "id": "S9 refuses a submission that just moved",
        "mutate": lambda pull: pull["meta"].update(updated_at="2026-12-16T11:55:00+00:00"),
        "expected": "S9 settle: idle for only 5 of 15 minutes",
    },
]


@pytest.mark.parametrize("case", SUBMISSION_CASES, ids=[case["id"] for case in SUBMISSION_CASES])
def test_submission_rule_table(sut, case):
    pull = submission_pull()
    if "mutate" in case:
        case["mutate"](pull)
    policy = sut.Policy(approve_repos=frozenset({SUBMISSION_REPO}), **case.get("policy", {}))

    decision = sut.decide(pull, policy, sut.Context(now=SUB_NOW))

    if "expected" in case:
        assert (decision.action, decision.reasons) == ("escalate", (case["expected"],))
    else:
        assert (decision.action, decision.reasons) == ("approved", ())
        assert decision.facts["version"] == "5.1796923440.c51cf5a6"


def test_submission_approval_body_names_the_marker_and_the_reviews(sut):
    facts = {
        "head_sha": SUBMISSION_HEAD,
        "build_url": SUB_BUILD,
        "version": "5.1796923440.c51cf5a6",
        "cpan_version": "",
    }

    body = sut.approval_body(f"{SUBMISSION_REPO}!70", facts, submission=True)

    assert (
        body.splitlines()[0] == f"Automated submission approval by src-review — rules S1-S9 passed, build {SUB_BUILD}."
    )
    assert "- reviews passed: legaldb, opensuse-review" in body
    assert f"- pull request: {SUBMISSION_REPO}!70 at {SUBMISSION_HEAD}" in body


def submission_run(sut, client, tmp_path, **policy: Any) -> Any:
    return sut.Run(
        client=client,
        policy=sut.Policy(approve_repos=frozenset({SUBMISSION_REPO}), **policy),
        ledger_path=tmp_path / "decisions.jsonl",
        ledger={},
        now=SUB_NOW,
        approve=True,
        merge=False,
    )


def test_approve_head_posts_the_approval_and_never_merges(sut, fake_httpx, tmp_path):
    pull = submission_pull()
    fake_httpx.on(SUBMISSION_REVIEWS, json_body={"id": 7}, status_code=200, method="POST")
    fake_httpx.on(
        SUBMISSION_REVIEWS,
        json_body=[{"user": {"login": "okurz"}, "state": "APPROVED", "commit_id": SUBMISSION_HEAD}],
        method="GET",
    )

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = submission_run(sut, client, tmp_path)
        decision = sut.decide(pull, run.policy, sut.Context(now=SUB_NOW))
        outcome = run.approve_head(pull, decision)

    assert (outcome.action, outcome.reasons) == ("approved", ())
    assert fake_httpx.paths() == [SUBMISSION_REVIEWS, SUBMISSION_REVIEWS]
    state = last_state(tmp_path / "decisions.jsonl")
    assert state["mode"] == "approve"
    assert state["approved_at"] == SUB_NOW.isoformat()
    assert "merged_at" not in state
    assert fake_httpx.bodies("POST")[0]["body"].startswith("Automated submission approval by src-review")


def test_approve_head_stops_at_the_daily_cap(sut, fake_httpx, tmp_path):
    pull = submission_pull()
    earlier = {
        (SUBMISSION_REPO, 71, "other"): {
            "repo": SUBMISSION_REPO,
            "pull": 71,
            "head_sha": "other",
            "mode": "approve",
            "approved_at": SUB_NOW.isoformat(),
        }
    }

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = submission_run(sut, client, tmp_path, max_approvals_per_day=1)
        run.ledger = earlier
        decision = sut.decide(pull, run.policy, sut.Context(now=SUB_NOW))
        outcome = run.approve_head(pull, decision)

    assert outcome.reasons == ("apply: 1 approvals per day reached",)
    assert fake_httpx.paths() == []


def test_approvals_today_counts_only_approve_mode(sut):
    ledger = {
        (SUBMISSION_REPO, 70, "a"): {"mode": "approve", "approved_at": SUB_NOW.isoformat()},
        (REPO, 1, "b"): {"mode": "merge", "approved_at": SUB_NOW.isoformat()},
    }

    assert sut.approvals_today(ledger, SUB_NOW) == 1


def test_validate_run_refuses_approve_repos_with_merge(sut):
    result = CliRunner().invoke(sut.app, ["--approve-repos", SUBMISSION_REPO, "--merge"])

    assert result.exit_code == 2
    assert "error: --approve-repos approves only" in result.output


def test_cli_snapshots_the_approve_repos_queue(sut, fake_httpx, mocker, tmp_path):
    mocker.patch.object(sut, "load_token", return_value="tok")
    fake_httpx.on(
        f"/api/v1/repos/{SUBMISSION_REPO}/pulls",
        json_body=[{"number": 70, "base": {"ref": "leap-16.1"}}, {"number": 71, "base": {"ref": "main"}}],
    )
    register_pull(fake_httpx, number=70, repo=SUBMISSION_REPO)

    result = CliRunner().invoke(
        sut.app,
        ["--dry-run", "--approve-repos", SUBMISSION_REPO, "--ledger", str(tmp_path / "ledger.jsonl")],
    )

    assert result.exit_code == 0
    assert result.output == f"escalate {SUBMISSION_REPO}!70: S1 submitter: cpanmirror is not the submission bot\n"
    assert "/api/v1/repos/issues/search" not in fake_httpx.paths()


def test_rows_from_pulls_approves_a_submission(sut, fake_httpx, tmp_path):
    pull = submission_pull()
    fake_httpx.on(SUBMISSION_REVIEWS, json_body={"id": 7}, status_code=200, method="POST")
    fake_httpx.on(
        SUBMISSION_REVIEWS,
        json_body=[{"user": {"login": "okurz"}, "state": "APPROVED", "commit_id": SUBMISSION_HEAD}],
        method="GET",
    )

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = submission_run(sut, client, tmp_path)
        rows = sut.rows_from_pulls([pull], run.policy, sut.Context(now=SUB_NOW), run)

    assert [(row.pull, row.action) for row in rows] == [(f"{SUBMISSION_REPO}!70", "approved")]


def test_approve_head_does_not_approve_one_head_twice(sut, fake_httpx, tmp_path):
    pull = submission_pull()
    fake_httpx.on(SUBMISSION_REVIEWS, json_body={"id": 7}, status_code=200, method="POST")
    fake_httpx.on(
        SUBMISSION_REVIEWS,
        json_body=[{"user": {"login": "okurz"}, "state": "APPROVED", "commit_id": SUBMISSION_HEAD}],
        method="GET",
    )

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = submission_run(sut, client, tmp_path)
        decision = sut.decide(pull, run.policy, sut.Context(now=SUB_NOW))
        first = run.approve_head(pull, decision)
        second = run.approve_head(pull, decision)

    assert (first.action, second.action) == ("approved", "approved")
    assert fake_httpx.paths() == [SUBMISSION_REVIEWS, SUBMISSION_REVIEWS]


def test_approve_head_refuses_a_head_that_moved_after_my_approval(sut, fake_httpx, tmp_path):
    pull = submission_pull()
    earlier = {
        (SUBMISSION_REPO, 70, "earlier"): {
            "repo": SUBMISSION_REPO,
            "pull": 70,
            "head_sha": "earlier",
            "mode": "approve",
            "approved_at": SUB_NOW.isoformat(),
        }
    }

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = submission_run(sut, client, tmp_path)
        run.ledger = earlier
        decision = sut.decide(pull, run.policy, sut.Context(now=SUB_NOW))
        outcome = run.approve_head(pull, decision)

    assert outcome.reasons == ("apply: the head moved after my approval of earlier",)
    assert fake_httpx.paths() == []


def test_approve_head_skips_a_head_the_actor_already_approved(sut, fake_httpx, tmp_path):
    pull = submission_pull()
    pull["reviews"].append({
        "author": "okurz",
        "state": "APPROVED",
        "commit_id": SUBMISSION_HEAD,
        "dismissed": False,
        "submitted_at": "2026-12-17T17:40:38+01:00",
    })

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = submission_run(sut, client, tmp_path)
        decision = sut.decide(pull, run.policy, sut.Context(now=SUB_NOW))
        outcome = run.approve_head(pull, decision)

    assert (outcome.action, outcome.reasons) == ("approved", ())
    assert fake_httpx.paths() == []
    assert last_state(tmp_path / "decisions.jsonl")["approved_at"] == SUB_NOW.isoformat()


def test_rows_from_pulls_skips_a_head_this_tool_already_approved(sut, fake_httpx, tmp_path):
    pull = submission_pull()

    with httpx.Client(base_url="https://src.opensuse.org") as client:
        run = submission_run(sut, client, tmp_path)
        run.ledger = {
            (SUBMISSION_REPO, 70, SUBMISSION_HEAD): {
                "repo": SUBMISSION_REPO,
                "pull": 70,
                "head_sha": SUBMISSION_HEAD,
                "mode": "approve",
                "approved_at": SUB_NOW.isoformat(),
            }
        }
        rows = sut.rows_from_pulls([pull], run.policy, sut.Context(now=SUB_NOW), run)

    assert rows == []
    assert fake_httpx.paths() == []
