"""Tests for src-review: queue selection, snapshots, the rule table and corpus replay."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parent.parent
CORPUS = ROOT / "test" / "fixtures" / "src-review"
REPO = "perl/perl-Data-Dump"
HEAD = "8da76560fcdc00ace1685d496cf41a13126a1cf2ad42dd8074b70d5934440c80"
BUILD_URL = "https://build.opensuse.org/project/show/home:autogits_obs_staging_bot:perl:PR:1269"
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
SETTLED = datetime(2026, 11, 26, 18, 36, 7, tzinfo=UTC)
SEPARATOR = "+" + "-" * 67
SOURCE0 = "+Source0:        https://cpan.metacpan.org/authors/id/G/GA/GARU/%{cpan_name}-%{cpan_version}.tar.gz"


@pytest.fixture
def sut(load_script):
    return load_script("src-review")


@pytest.fixture
def good(sut) -> dict:
    """Return the recorded Data-Dump pull request, which passes every rule."""
    return next(pull for pull in sut.load_pulls(CORPUS) if pull["repo"] == REPO)


def decide(sut, pull, *, ctx: dict | None = None, **policy: Any) -> Any:
    return sut.decide(pull, sut.Policy(**policy), sut.Context(**({"now": NOW} | (ctx or {}))))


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


def test_normalize_cpan_version_is_one_shell_seam(sut, fake_subprocess):
    fake_subprocess.on(["perl", "-Mversion"], stdout="v1.280.0\n")

    sut.normalize_cpan_version("1.28")

    assert fake_subprocess.commands(["perl"]) == [
        ["perl", "-Mversion", "-e", "print version->parse($ARGV[0])->normal", "1.28"]
    ]


def test_head_commit_picks_the_head_of_several_commits(sut, good):
    good["commits"].insert(0, {**good["commits"][0], "sha": "earlier"})

    assert sut.head_commit(good)["sha"] == HEAD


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
        "id": "G3 refuses a build comment older than the head",
        "mutate": lambda pull: pull.update(
            comments=[
                {**comment, "created_at": "2026-11-20T00:00:00Z"}
                for comment in pull["comments"]
                if "successful" in comment["body"]
            ]
        ),
        "expected": "G3 build: the newest build comment predates the head",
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
        "id": "G6 refuses a build dependency delta",
        "mutate": lambda pull: pull.update(
            diff=pull["diff"].replace(
                "+Provides:       perl(Data::Dump) = %{version}",
                "+BuildRequires:  perl(Module::CoreList)\n+Provides:       perl(Data::Dump) = %{version}",
            )
        ),
        "expected": "G6 spec delta: unexpected spec key BuildRequires",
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
        "escalate perl/perl-Business-ISBN-Data!36: G3 build: the newest build comment predates the head",
        "merge perl/perl-Data-Dump!1",
        "merge perl/perl-Event!1",
        "skip perl/perl-File-Path!1: skipped: WIP",
        "escalate perl/perl-JSON-Schema-Tiny!3: G6 spec delta: unexpected spec key BuildRequires",
        "merge perl/perl-MIME-tools!4",
        "escalate perl/perl-Sereal-Decoder!8: G3 build: the newest build comment predates the head",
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

    result = CliRunner().invoke(sut.app, ["--dry-run", "--only", f"{REPO}!1", "--record", str(tmp_path)])

    assert result.exit_code == 0
    assert result.output == f"escalate {REPO}!1: G2 files: changed files are []\n"
    assert json.loads((tmp_path / REPO / "1.json").read_text())["repo"] == REPO


def test_cli_snapshots_the_search_queue(sut, fake_httpx, mocker):
    mocker.patch.object(sut, "load_token", return_value="tok")
    register_pull(fake_httpx)
    fake_httpx.on("/api/v1/repos/issues/search", json_body=[{"repository": {"full_name": REPO}, "number": 1}])

    result = CliRunner().invoke(sut.app, ["--dry-run", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output)["rows"] == [
        {
            "pull": f"{REPO}!1",
            "action": "escalate",
            "reasons": ["G2 files: changed files are []"],
            "facts": {"head_sha": "8da7656", "build_url": "", "version": "", "cpan_version": ""},
        }
    ]
