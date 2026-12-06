"""Tests for review-bot-batch: scope parsing, selection, checkout mapping and dispatch."""

import argparse
import json
import os
import pathlib
import subprocess
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def sut(load_script):
    return load_script("review-bot-batch")


@pytest.fixture(autouse=True)
def cache(sut, mocker, tmp_path):
    """Point every ledger of a test at a temporary cache, never at ~/.cache/review-bot."""
    target = tmp_path / "cache"
    mocker.patch.object(sut, "cache_dir", return_value=target)
    return target


@pytest.fixture(autouse=True)
def gh_as_bot_stub(tmp_path, monkeypatch):
    """Answer every shim call as a failure, so no test reads a host token or the network."""
    stub = tmp_path / "gh-as-bot"
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("REVIEW_BOT_GH_AS_BOT", str(stub))
    return stub


def test_gh_as_bot_prefers_the_env_override(sut, monkeypatch):
    monkeypatch.setenv("REVIEW_BOT_GH_AS_BOT", "/opt/gh-as-bot")

    assert sut.gh_as_bot() == "/opt/gh-as-bot"


def test_gh_as_bot_falls_back_to_the_shim_beside_the_batch(sut, monkeypatch):
    monkeypatch.delenv("REVIEW_BOT_GH_AS_BOT", raising=False)

    assert sut.gh_as_bot() == str(Path(sut.__file__).resolve().parent / "gh-as-bot")


def make_candidate(sut, *, number=1, repo="os-autoinst/openQA", author="okurz", draft=False, created="2026-01-01"):
    return sut.Candidate(
        repo=repo,
        number=number,
        title="A change",
        author=author,
        created_at=created,
        is_draft=draft,
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:os-autoinst/openQA.git", "os-autoinst/openQA"),
        ("https://github.com/os-autoinst/openQA", "os-autoinst/openQA"),
        ("https://github.com/os-autoinst/openQA.git", "os-autoinst/openQA"),
        ("https://gitlab.com/os-autoinst/openQA", None),
        ("", None),
    ],
)
def test_parse_github_repo(sut, url, expected):
    assert sut.parse_github_repo(url) == expected


def test_candidate_url_and_slug(sut):
    cand = make_candidate(sut, number=8141, repo="os-autoinst/openQA")
    assert cand.url == "https://github.com/os-autoinst/openQA/pull/8141"
    assert cand.slug == "os-autoinst-openQA-8141"


def test_census_scopes_cover_owners_and_repos(sut):
    assert sut.census_scopes(["os-autoinst"], ["openSUSE/qem-bot"]) == [
        "user:os-autoinst is:pr is:open archived:false",
        "repo:openSUSE/qem-bot is:pr is:open archived:false",
    ]


def census_node(*, reviews: str = "", comments: str = "", head: str = "h1") -> dict[str, Any]:
    return {
        "number": 7779,
        "title": "A change",
        "isDraft": False,
        "createdAt": "2026-08-19T13:54:26Z",
        "updatedAt": "2026-11-25T23:07:12Z",
        "headRefOid": head,
        "repository": {"nameWithOwner": "os-autoinst/openQA"},
        "author": {"login": "okurz"},
        "commits": {"nodes": [{"commit": {"committedDate": "2026-11-25T22:41:16Z"}}]},
        "reviews": {"nodes": json.loads(reviews or "[]")},
        "comments": {"nodes": json.loads(comments or "[]")},
    }


def bot_review(state: str, commit: str, submitted: str, login: str = "os-autoinst-review") -> dict[str, Any]:
    return {"author": {"login": login}, "state": state, "submittedAt": submitted, "commit": {"oid": commit}}


def test_facts_from_node_reads_head_reviews_and_author(sut):
    node = census_node(
        reviews=json.dumps([
            bot_review("CHANGES_REQUESTED", "old", "2026-11-24T05:34:43Z"),
            bot_review("APPROVED", "h1", "2026-11-25T16:24:23Z", login="Martchus"),
            bot_review("APPROVED", "h1", "2026-11-25T16:24:23Z", login="dependabot[bot]"),
            bot_review("COMMENTED", "h1", "2026-11-25T07:53:21Z", login="okurz"),
        ])
    )
    facts = sut.facts_from_node(node, "os-autoinst-review")
    assert (facts.repo, facts.number, facts.author) == ("os-autoinst/openQA", 7779, "okurz")
    assert (facts.head, facts.head_at) == ("h1", "2026-11-25T22:41:16Z")
    assert facts.bot_reviews == (sut.BotReview("CHANGES_REQUESTED", "old", "2026-11-24T05:34:43Z"),)
    assert facts.human_reviewers == 1
    assert facts.candidate.slug == "os-autoinst-openQA-7779"
    assert facts.state.has_bot_block is True
    assert facts.state.blocked_on_head is False


def test_facts_from_node_keeps_the_bots_own_comments_out_of_the_human_activity(sut):
    node = census_node(
        reviews=json.dumps([bot_review("COMMENTED", "h1", "2026-12-03T10:13:29Z")]),
        comments=json.dumps([
            {"author": {"login": "os-autoinst-review"}, "createdAt": "2026-12-03T11:12:56Z"},
            {"author": {"login": "perlpunk"}, "createdAt": "2026-11-30T08:00:00Z"},
        ]),
    )
    facts = sut.facts_from_node(node, "os-autoinst-review")
    assert facts.human_activity_at == "2026-11-30T08:00:00Z"


def test_facts_from_node_reads_the_human_activity_from_reviews_too(sut):
    node = census_node(
        reviews=json.dumps([
            bot_review("COMMENTED", "h1", "2026-12-03T10:13:29Z"),
            bot_review("CHANGES_REQUESTED", "h1", "2026-12-04T09:00:00Z", login="asmorodskyi"),
        ])
    )
    facts = sut.facts_from_node(node, "os-autoinst-review")
    assert facts.human_activity_at == "2026-12-04T09:00:00Z"


def test_census_pages_until_the_scope_is_exhausted(sut, mocker):
    first = {"pageInfo": {"hasNextPage": True, "endCursor": "c1"}, "nodes": [census_node()]}
    second = {"pageInfo": {"hasNextPage": False, "endCursor": "c2"}, "nodes": []}
    run = mocker.patch.object(sut, "run")
    run.side_effect = [
        MagicMock(returncode=0, stderr="", stdout=json.dumps({"data": {"search": first}})),
        MagicMock(returncode=0, stderr="", stdout=json.dumps({"data": {"search": second}})),
    ]
    got = sut.fetch_census(["os-autoinst"], [], "os-autoinst-review")
    assert [facts.number for facts in got] == [7779]
    assert run.call_count == 2
    assert run.call_args_list[0].args[0][:3] == [sut.gh_as_bot(), "api", "graphql"]
    assert any(arg.startswith("cursor=") for arg in run.call_args_list[1].args[0])


def test_census_reports_a_gh_failure(sut, mocker):
    mocker.patch.object(sut, "run", return_value=MagicMock(returncode=1, stderr="boom", stdout=""))
    with pytest.raises(RuntimeError, match=r"census failed for user:os-autoinst .*: boom"):
        sut.fetch_census(["os-autoinst"], [], "os-autoinst-review")


def make_facts(
    sut,
    *,
    number=1,
    repo="os-autoinst/openQA",
    author="okurz",
    draft=False,
    created="2026-11-15T00:00:00Z",
    updated="2026-11-15T00:00:00Z",
    head="h1",
    head_at="2026-11-15T00:00:00Z",
    reviews=(),
    human="",
):
    return sut.PrFacts(
        repo=repo,
        number=number,
        title="A change",
        author=author,
        created_at=created,
        updated_at=updated,
        head=head,
        head_at=head_at,
        is_draft=draft,
        bot_reviews=tuple(sut.BotReview(state, commit, submitted) for state, commit, submitted in reviews),
        human_activity_at=human,
        human_reviewers=0,
    )


CUTOFF = "2026-11-01T00:00:00Z"


def test_obligation_c1_when_the_head_moved_past_the_verdict(sut):
    facts = make_facts(sut, reviews=[("CHANGES_REQUESTED", "old", "2026-11-01T00:00:00Z")])
    assert sut.obligation(facts, cutoff=CUTOFF) == ("C1", "2026-11-15T00:00:00Z")


def test_obligation_c1_when_the_bot_only_commented_on_an_older_head(sut):
    facts = make_facts(sut, reviews=[("COMMENTED", "old", "2026-11-01T00:00:00Z")])
    assert sut.obligation(facts, cutoff=CUTOFF) == ("C1", "2026-11-15T00:00:00Z")


def test_obligation_c2_when_a_human_comment_follows_the_verdict_on_the_head(sut):
    facts = make_facts(
        sut,
        head="h1",
        updated="2026-11-20T00:00:00Z",
        human="2026-11-20T00:00:00Z",
        reviews=[("APPROVED", "h1", "2026-11-15T00:00:00Z")],
    )
    assert sut.obligation(facts, cutoff=CUTOFF) == ("C2", "2026-11-15T00:00:00Z")


def test_obligation_is_none_when_only_the_bot_moved_the_pr_after_its_verdict(sut):
    facts = make_facts(
        sut,
        head="h1",
        updated="2026-12-03T11:12:56Z",
        reviews=[("CHANGES_REQUESTED", "h1", "2026-11-24T05:29:27Z"), ("COMMENTED", "h1", "2026-12-03T10:13:29Z")],
    )
    assert sut.obligation(facts, cutoff=CUTOFF) is None


def test_obligation_is_none_when_the_human_activity_precedes_the_verdict(sut):
    facts = make_facts(
        sut,
        head="h1",
        human="2026-11-14T00:00:00Z",
        reviews=[("APPROVED", "h1", "2026-11-15T00:00:00Z")],
    )
    assert sut.obligation(facts, cutoff=CUTOFF) is None


def test_obligation_prefers_c1_over_a_human_comment_on_an_older_head(sut):
    facts = make_facts(
        sut,
        head="h2",
        human="2026-11-20T00:00:00Z",
        reviews=[("CHANGES_REQUESTED", "h1", "2026-11-15T00:00:00Z")],
    )
    assert sut.obligation(facts, cutoff=CUTOFF) == ("C1", "2026-11-15T00:00:00Z")


def test_obligation_is_none_when_the_verdict_covers_the_head(sut):
    facts = make_facts(
        sut, head="h1", updated="2026-11-15T00:00:00Z", reviews=[("APPROVED", "h1", "2026-11-15T00:00:00Z")]
    )
    assert sut.obligation(facts, cutoff=CUTOFF) is None


@pytest.mark.parametrize(("created", "expected"), [("2026-11-15T00:00:00Z", "C3"), ("2026-08-19T00:00:00Z", "C4")])
def test_obligation_orders_an_unreviewed_pr_by_age(sut, created, expected):
    facts = make_facts(sut, created=created)
    assert sut.obligation(facts, cutoff=CUTOFF) == (expected, created)


def test_parse_stamp_reads_both_stamp_forms(sut):
    assert sut.parse_stamp("2026-11-25T22:41:16Z") == sut.parse_stamp("2026-11-25T23:41:16+01:00")


@pytest.mark.parametrize(("seconds", "expected"), [(30, "30s"), (120, "2m"), (7200, "2h"), (864000, "10d")])
def test_format_wait_picks_the_largest_whole_unit(sut, seconds, expected):
    assert sut.format_wait(seconds) == expected


def test_wait_seconds_measures_the_owed_time(sut):
    assert sut.wait_seconds("2026-11-20T00:00:00Z", now="2026-11-25T00:00:00Z") == 5 * 86400


def test_record_wait_appends_the_class_the_cycle_and_the_wait(sut, tmp_path):
    path = tmp_path / "waits.csv"
    sut.record_wait(
        path,
        make_candidate(sut, number=7779),
        ("C1", "2026-11-20T00:00:00Z"),
        cycle="20261126-111041-000",
        now="2026-11-25T00:00:00Z",
    )
    sut.record_wait(
        path,
        make_candidate(sut, number=7775),
        ("C4", "2026-08-19T00:00:00Z"),
        cycle="20261126-111041-000",
        now="2026-11-25T00:00:00Z",
    )
    assert path.read_text().splitlines() == [
        "# v3 stamp,repo,number,cycle,class,owed_since,wait_seconds,outcome",
        "2026-11-25T00:00:00Z,os-autoinst/openQA,7779,20261126-111041-000,C1,2026-11-20T00:00:00Z,432000,ok",
        "2026-11-25T00:00:00Z,os-autoinst/openQA,7775,20261126-111041-000,C4,2026-08-19T00:00:00Z,8467200,ok",
    ]


def test_record_wait_keeps_the_header_and_the_newest_rows_when_trimming(sut, tmp_path, mocker):
    mocker.patch.object(sut, "MAX_WAIT_ROWS", 4)
    path = tmp_path / "waits.csv"
    for number in range(1, 6):
        sut.record_wait(path, make_candidate(sut, number=number), ("C1", "2026-11-20T00:00:00Z"), cycle="c")
    lines = path.read_text().splitlines()
    assert lines[0].startswith("# v3")
    assert [line.split(",")[2] for line in lines[1:]] == ["4", "5"]


def test_load_waits_reads_both_row_versions_and_skips_junk(sut, tmp_path, mocker):
    mocker.patch.object(sut, "stamp_days_ago", return_value="2026-11-20T00:00:00Z")
    path = tmp_path / "waits.csv"
    path.write_text(
        "# v2 stamp,repo,number,cycle,class,owed_since,wait_seconds\n"
        "2026-11-25T00:00:00Z,os-autoinst/openQA,7779,cycle-1,C1,2026-11-20T00:00:00Z,432000\n"
        "2026-11-25T00:00:00Z,os-autoinst/openQA,7775,C4,2026-08-19T00:00:00Z,60\n"
        "junk\n"
        "\n"
    )
    assert sut.load_waits(path) == [
        sut.Wait("2026-11-25T00:00:00Z", "cycle-1", "C1", 432000.0),
        sut.Wait("2026-11-25T00:00:00Z", "", "C4", 60.0),
    ]


def test_load_waits_drops_rows_outside_the_window(sut, tmp_path, mocker):
    mocker.patch.object(sut, "stamp_days_ago", return_value="2026-11-20T00:00:00Z")
    path = tmp_path / "waits.csv"
    path.write_text(
        "2026-11-19T00:00:00Z,os-autoinst/openQA,1,cycle-1,C1,2026-11-19T00:00:00Z,60\n"
        "2026-11-25T00:00:00Z,os-autoinst/openQA,2,cycle-1,C1,2026-11-25T00:00:00Z,60\n"
    )
    assert [wait.stamp for wait in sut.load_waits(path)] == ["2026-11-25T00:00:00Z"]


def test_load_waits_treats_a_missing_ledger_as_empty(sut, tmp_path):
    assert sut.load_waits(tmp_path / "absent.csv") == []


def test_latency_reports_count_worst_and_percentile(sut):
    waits = [sut.Wait("2026-11-25T00:00:00Z", "c", "C1", seconds) for seconds in (60.0, 120.0, 7200.0, 3.0)]
    summary = sut.latency(waits, "C1")
    assert summary == sut.Latency(count=4, max_seconds=7200.0, p95_seconds=7200.0)
    assert sut.latency(waits, "C2") is None


def test_throughput_counts_rows_per_cycle(sut):
    waits = [
        sut.Wait("2026-11-25T00:00:00Z", "cycle-1", "C4", 1.0),
        sut.Wait("2026-11-25T00:00:00Z", "cycle-1", "C4", 1.0),
        sut.Wait("2026-11-25T00:00:00Z", "cycle-2", "C4", 1.0),
        sut.Wait("2026-11-25T00:00:00Z", "cycle-2", "C1", 1.0),
    ]
    assert sut.throughput(waits, "C4") == pytest.approx(1.5)
    assert sut.throughput(waits, "C3") == pytest.approx(0.0)


def test_latency_report_names_every_class(sut):
    waits = [
        sut.Wait("2026-11-25T00:00:00Z", "cycle-1", "C1", 3600.0),
        sut.Wait("2026-11-25T00:00:00Z", "cycle-1", "C4", 60.0),
    ]
    assert sut.latency_report(waits) == "C1 max 1h p95 1h n=1 · C2 none · C3 none · C4 1.0/cycle n=1"


def make_state(sut, *, head="h", **fields: Any):
    return sut.PrState(head=head, **fields)


def make_outcome(sut, *, ok: bool, skipped: bool = False, log: str = "/log/1"):
    return sut.ReviewOutcome(ok=ok, skipped=skipped, log=Path(log))


def write_log(handle: Any, text: str) -> MagicMock:
    handle.write(text)
    proc = MagicMock(returncode=0)
    proc.wait.return_value = 0
    return proc


def test_pr_state_marks_head_review(sut, mocker):
    view = MagicMock(returncode=0, stdout="abc123\n", stderr="")
    reviews = MagicMock(
        returncode=0,
        stdout=(
            "os-autoinst-review\tCOMMENTED\tabc123\n"
            "os-autoinst-review\tAPPROVED\told\n"
            "alice\tAPPROVED\tabc123\n"
            "alice\tCOMMENTED\told\n"
            "dependabot[bot]\tAPPROVED\tabc123\n"
        ),
        stderr="",
    )
    run = mocker.patch.object(sut, "run", side_effect=[view, reviews])
    state = sut.pr_state(make_candidate(sut), "os-autoinst-review")
    assert state.reviewed_on_head is True
    assert state.has_bot_block is False
    assert "--paginate" in run.call_args_list[1].args[0]
    assert "?per_page=100" in run.call_args_list[1].args[0][3]


def test_pr_state_detects_stale_block(sut, mocker):
    view = MagicMock(returncode=0, stdout="abc123", stderr="")
    reviews = MagicMock(returncode=0, stdout="os-autoinst-review\tCHANGES_REQUESTED\told\n", stderr="")
    mocker.patch.object(sut, "run", side_effect=[view, reviews])
    state = sut.pr_state(make_candidate(sut), "os-autoinst-review")
    assert state.reviewed_on_head is False
    assert state.has_bot_block is True
    assert state.blocked_on_head is False


def test_pr_state_detects_block_on_head(sut, mocker):
    view = MagicMock(returncode=0, stdout="abc123", stderr="")
    reviews = MagicMock(returncode=0, stdout="os-autoinst-review\tCHANGES_REQUESTED\tabc123\n", stderr="")
    mocker.patch.object(sut, "run", side_effect=[view, reviews])
    state = sut.pr_state(make_candidate(sut), "os-autoinst-review")
    assert state.reviewed_on_head is True
    assert state.has_bot_block is True
    assert state.blocked_on_head is True


def test_pr_state_lifts_the_block_when_the_bot_approves_later(sut, mocker):
    view = MagicMock(returncode=0, stdout="abc123", stderr="")
    reviews = MagicMock(
        returncode=0,
        stdout="os-autoinst-review\tCHANGES_REQUESTED\tabc123\nos-autoinst-review\tAPPROVED\tabc123\n",
        stderr="",
    )
    mocker.patch.object(sut, "run", side_effect=[view, reviews])
    state = sut.pr_state(make_candidate(sut), "os-autoinst-review")
    assert state.reviewed_on_head is True
    assert state.has_bot_block is False


def test_pr_state_keeps_the_block_across_a_later_bot_comment(sut, mocker):
    view = MagicMock(returncode=0, stdout="abc123", stderr="")
    reviews = MagicMock(
        returncode=0,
        stdout="os-autoinst-review\tCHANGES_REQUESTED\tabc123\nos-autoinst-review\tCOMMENTED\tabc123\n",
        stderr="",
    )
    mocker.patch.object(sut, "run", side_effect=[view, reviews])
    state = sut.pr_state(make_candidate(sut), "os-autoinst-review")
    assert state.has_bot_block is True
    assert state.blocked_on_head is True


def test_pr_state_raises_when_reviews_cannot_be_read(sut, mocker):
    view = MagicMock(returncode=0, stdout="abc123", stderr="")
    reviews = MagicMock(returncode=1, stdout="", stderr="rate limited")
    mocker.patch.object(sut, "run", side_effect=[view, reviews])
    with pytest.raises(RuntimeError, match="cannot read reviews of os-autoinst/openQA#1: rate limited"):
        sut.pr_state(make_candidate(sut), "os-autoinst-review")


def owed_from(sut, facts, *, skips=None, cutoff=CUTOFF, **kwargs: Any):
    candidates, owed = sut.owed_work(facts, "os-autoinst-review", skips=skips or {}, cutoff=cutoff, **kwargs)
    return [cand.number for cand in candidates], owed


def test_owed_work_drops_drafts_bot_authors_and_dependency_bots(sut):
    facts = [
        make_facts(sut, number=1),
        make_facts(sut, number=2, author="os-autoinst-review"),
        make_facts(sut, number=3, draft=True),
        make_facts(sut, number=4, author="dependabot[bot]"),
    ]
    assert owed_from(sut, facts)[0] == [1]
    assert owed_from(sut, facts, include_bots=True)[0] == [1, 4]


def test_owed_work_only_blocked_keeps_the_bot_block(sut):
    block = [("CHANGES_REQUESTED", "old", "2026-11-01T00:00:00Z")]
    facts = [make_facts(sut, number=1), make_facts(sut, number=2, reviews=block), make_facts(sut, number=3)]
    assert owed_from(sut, facts, only_blocked=True)[0] == [2]


def test_owed_work_drops_a_head_the_bot_deliberately_skipped(sut):
    recent = (datetime.now(UTC) - timedelta(days=2)).isoformat().replace("+00:00", "Z")
    facts = [make_facts(sut, number=1, head="h1", human=recent)]
    parked = {"os-autoinst/openQA#1": f"h1@{recent}"}
    assert owed_from(sut, facts, skips=parked)[0] == []
    assert owed_from(sut, facts, skips={"os-autoinst/openQA#1": f"old@{recent}"})[0] == [1]
    assert owed_from(sut, facts, skips=parked, recheck=True)[0] == [1]


def test_a_human_answer_after_the_skip_owes_a_review_again(sut):
    answered = [make_facts(sut, number=1, head="h1", human="2026-11-06T00:00:00Z")]
    parked = {"os-autoinst/openQA#1": "h1@2026-11-05T00:00:00Z"}
    assert owed_from(sut, answered, skips=parked)[0] == [1]


def test_an_unstamped_skip_parks_nothing(sut):
    facts = [make_facts(sut, number=1, head="h1")]
    assert owed_from(sut, facts, skips={"os-autoinst/openQA#1": "h1"})[0] == [1]


def test_a_skip_older_than_skip_max_age_days_expires(sut):
    old_stamp = (datetime.now(UTC) - timedelta(days=8)).isoformat().replace("+00:00", "Z")
    facts = [make_facts(sut, number=1, head="h1")]
    assert owed_from(sut, facts, skips={"os-autoinst/openQA#1": f"h1@{old_stamp}"})[0] == [1]


def test_a_skip_younger_than_skip_max_age_days_still_holds(sut):
    recent_stamp = (datetime.now(UTC) - timedelta(days=3)).isoformat().replace("+00:00", "Z")
    facts = [make_facts(sut, number=1, head="h1", human=recent_stamp)]
    assert owed_from(sut, facts, skips={"os-autoinst/openQA#1": f"h1@{recent_stamp}"})[0] == []


def test_owed_work_reports_the_class_and_the_owed_since(sut):
    moved = [("CHANGES_REQUESTED", "old", "2026-11-01T00:00:00Z")]
    facts = [make_facts(sut, number=1, reviews=moved), make_facts(sut, number=4, created="2026-08-19T00:00:00Z")]
    _, owed = owed_from(sut, facts)
    assert owed == {
        ("os-autoinst/openQA", 1): ("C1", "2026-11-15T00:00:00Z"),
        ("os-autoinst/openQA", 4): ("C4", "2026-08-19T00:00:00Z"),
    }


def test_owed_work_recheck_adds_the_c5_class(sut):
    covered = [("APPROVED", "h1", "2026-11-15T00:00:00Z")]
    facts = [make_facts(sut, number=1, reviews=covered)]
    assert owed_from(sut, facts)[0] == []
    assert owed_from(sut, facts, recheck=True)[1] == {("os-autoinst/openQA", 1): ("C5", "2026-11-15T00:00:00Z")}


@pytest.mark.parametrize(("shard", "expected"), [((1, 3), [1, 4]), ((2, 3), [2]), ((3, 3), [3])])
def test_owed_work_shards_partition_the_universe(sut, shard, expected):
    facts = [make_facts(sut, number=n) for n in range(1, 5)]
    assert owed_from(sut, facts, shard=shard)[0] == expected


def test_select_owed_reserves_slots_for_the_backlog(sut):
    moved = [("CHANGES_REQUESTED", "old", "2026-11-01T00:00:00Z")]
    facts = [make_facts(sut, number=n, reviews=moved) for n in range(1, 6)]
    facts.extend((
        make_facts(sut, number=10, created="2026-11-10T00:00:00Z"),
        make_facts(sut, number=20, created="2026-08-19T00:00:00Z"),
    ))
    candidates, owed = sut.owed_work(facts, "os-autoinst-review", skips={}, cutoff=CUTOFF)
    assert [cand.number for cand in sut.select_owed(candidates, owed, 4)] == [1, 2, 10, 20]


def test_select_owed_orders_by_class_then_owed_age(sut):
    moved = [("CHANGES_REQUESTED", "old", "2026-11-01T00:00:00Z")]
    facts = [
        make_facts(sut, number=1, reviews=moved),
        make_facts(sut, number=2, created="2026-08-19T00:00:00Z"),
        make_facts(sut, number=3, created="2026-11-10T00:00:00Z"),
    ]
    candidates, owed = sut.owed_work(facts, "os-autoinst-review", skips={}, cutoff=CUTOFF)
    assert [cand.number for cand in sut.select_owed(candidates, owed, 3)] == [1, 3, 2]
    assert [cand.number for cand in sut.select_owed(candidates, owed, 1)] == [1]


@pytest.mark.parametrize(
    ("value", "expected"), [("1/3", (1, 3)), ("3/3", (3, 3)), ("0/3", None), ("4/3", None), ("x", None)]
)
def test_parse_shard_accepts_one_based_ranges_only(sut, value, expected):
    if expected is None:
        with pytest.raises(argparse.ArgumentTypeError):
            sut.parse_shard(value)
    else:
        assert sut.parse_shard(value) == expected


def test_review_command_pi_is_default_and_forwards_model_and_extra_args(sut, tmp_path):
    cand = make_candidate(sut, number=7)
    assert sut.review_command(cand, tmp_path, dry_run=False) == [
        "pi",
        "--no-mcp",
        "-p",
        "/review-as-bot https://github.com/os-autoinst/openQA/pull/7 --post --no-test-run",
    ]
    assert sut.review_command(cand, tmp_path, dry_run=True, model="provider/model", extra_args=["--verbose"]) == [
        "pi",
        "--no-mcp",
        "--model",
        "provider/model",
        "--verbose",
        "-p",
        "/review-as-bot https://github.com/os-autoinst/openQA/pull/7 --dry-run --no-test-run",
    ]


def test_review_command_opencode_uses_command_flag_and_bare_prompt(sut, tmp_path):
    cand = make_candidate(sut, number=7)
    assert sut.review_command(
        cand,
        tmp_path,
        runner="opencode",
        dry_run=True,
        model="google/gemini-3-flash-preview",
        auto=True,
    ) == [
        "opencode",
        "run",
        "--dir",
        str(tmp_path),
        "--auto",
        "-m",
        "google/gemini-3-flash-preview",
        "--command",
        "review-as-bot",
        "https://github.com/os-autoinst/openQA/pull/7 --dry-run --no-test-run",
    ]


def test_review_command_opencode_without_auto_or_model_keeps_flags_absent(sut, tmp_path):
    cand = make_candidate(sut, number=7)
    cmd = sut.review_command(cand, tmp_path, runner="opencode", dry_run=False)
    assert cmd == [
        "opencode",
        "run",
        "--dir",
        str(tmp_path),
        "--command",
        "review-as-bot",
        "https://github.com/os-autoinst/openQA/pull/7 --post --no-test-run",
    ]


def test_review_command_comment_only_appends_comment_flag(sut, tmp_path):
    cand = make_candidate(sut, number=7)
    assert sut.review_command(cand, tmp_path, dry_run=False, comment_only=True)[-1].endswith(
        "--post --comment --no-test-run"
    )
    assert sut.review_command(cand, tmp_path, runner="opencode", dry_run=True, comment_only=True)[-1].endswith(
        "--dry-run --comment --no-test-run"
    )


def test_review_command_bwrap_wraps_the_pi_argv_in_the_sandbox(sut, tmp_path):
    cand = make_candidate(sut, number=7)
    cmd = sut.review_command(
        cand,
        tmp_path,
        runner="bwrap",
        dry_run=True,
        model="helmcode/deepseek-v4-flash",
        out_dir=tmp_path / "out",
        worktree=Path("/tmp/os-autoinst-openQA-7"),
    )
    assert cmd[0] == sut.bwrap_runner()
    assert cmd[1:3] == ["--out", str(tmp_path / "out")]
    assert cmd[3:5] == ["--worktree", "/tmp/os-autoinst-openQA-7"]
    assert cmd[5:7] == ["--checkout", str(tmp_path)]
    assert cmd[7:9] == ["--route", "helmcode"]
    assert cmd[9] == "--"
    assert cmd[10:] == [
        "pi",
        "--no-mcp",
        "--model",
        "helmcode/deepseek-v4-flash",
        "-p",
        "/review-as-bot https://github.com/os-autoinst/openQA/pull/7 --dry-run --no-test-run",
    ]


def test_review_command_bwrap_without_a_model_omits_the_route(sut, tmp_path):
    cmd = sut.review_command(
        make_candidate(sut, number=7),
        tmp_path,
        runner="bwrap",
        dry_run=False,
        out_dir=tmp_path,
        worktree=tmp_path / "wt",
    )
    assert "--route" not in cmd


@pytest.mark.parametrize(("out_dir", "worktree"), [(None, Path("/tmp/wt")), (Path("/tmp/out"), None)])
def test_review_command_bwrap_needs_the_out_dir_and_the_worktree(sut, tmp_path, out_dir, worktree):
    with pytest.raises(ValueError, match="needs the out dir and the worktree"):
        sut.review_command(
            make_candidate(sut, number=7),
            tmp_path,
            runner="bwrap",
            dry_run=True,
            out_dir=out_dir,
            worktree=worktree,
        )


def test_bwrap_runner_falls_back_to_the_local_bin(sut, mocker):
    mocker.patch.object(sut.shutil, "which", return_value=None)
    assert sut.bwrap_runner() == str(Path.home() / "bin" / "pi-review-bwrap")


def test_run_review_wraps_the_session_when_the_bwrap_runner_is_selected(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    popen = fake_session(mocker, sut)
    sut.run_review(make_candidate(sut, number=1), tmp_path, runner="bwrap", dry_run=True, log_dir=tmp_path, timeout=5)
    assert popen.call_args.args[0][0] == sut.bwrap_runner()
    assert str(tmp_path) in popen.call_args.args[0]


def test_review_command_never_lets_a_session_run_pr_code(sut, tmp_path):
    cand = make_candidate(sut, number=7)
    for runner in ("pi", "opencode"):
        for dry_run in (True, False):
            assert sut.review_command(cand, tmp_path, runner=runner, dry_run=dry_run)[-1].endswith("--no-test-run")


@pytest.mark.parametrize(
    ("returncode", "output", "expected"),
    [
        (0, "submitted", True),
        (1, "submitted", False),
        (0, "--- REVIEW FAILED (github x) ---", False),
        (0, "--- REVIEW BLOCKED (write gate, not posted) ---", False),
    ],
)
def test_review_succeeded(sut, returncode, output, expected):
    assert sut.review_succeeded(returncode, output) is expected


def test_review_skipped_detects_the_marker(sut):
    assert sut.review_skipped("--- REVIEW SKIPPED (github o/r#1, nothing new) ---") is True
    assert sut.review_skipped("Verdict: APPROVE") is False


def test_skip_cache_round_trip_and_malformed_cache(sut, tmp_path):
    cache = tmp_path / "nested" / "skipped.json"
    assert sut.load_skips(cache) == {}
    sut.save_skips(cache, {"o/r#1": "abc"})
    assert sut.load_skips(cache) == {"o/r#1": "abc"}
    cache.write_text("[1, 2]")
    assert sut.load_skips(cache) == {}
    cache.write_text("{not json")
    assert sut.load_skips(cache) == {}


def test_record_skip_keys_the_head_by_repo_and_number(sut, tmp_path):
    cache = tmp_path / "skipped.json"
    skips: dict[str, str] = {}
    sut.record_skip(cache, make_candidate(sut, number=7, repo="o/r"), make_state(sut, head="abc"), skips)
    head, stamp = sut.skip_record(sut.load_skips(cache)["o/r#7"])
    assert head == "abc"
    assert len(stamp) == len("2026-12-04T20:00:00Z")


def test_post_and_confirm_refuses_a_second_review_on_the_same_head(sut, tmp_path, mocker):
    mocker.patch.object(
        sut,
        "read_handover",
        return_value=sut.Handover(directory=tmp_path, event="APPROVE", body="", inline=(), replies=()),
    )
    post = mocker.patch.object(sut, "post_handover")
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, head="abc", reviewed_on_head=True))
    ok, reason = sut.post_and_confirm(
        make_candidate(sut), tmp_path, "bot", make_outcome(sut, ok=True, log=str(tmp_path))
    )
    assert (ok, reason) == (True, "already reviewed on abc")
    assert post.call_count == 0


def test_confirm_posted_accepts_a_skip_without_a_review(sut, mocker):
    mocker.patch.object(sut, "pr_state", side_effect=AssertionError("a skip needs no API lookup"))

    assert sut.confirm_posted(make_candidate(sut), "bot", make_outcome(sut, ok=True, skipped=True), dry_run=False) == (
        True,
        "",
    )


def test_confirm_posted_rejects_a_skip_that_failed(sut, mocker):
    mocker.patch.object(sut, "pr_state", side_effect=AssertionError("a skip needs no API lookup"))

    assert sut.confirm_posted(make_candidate(sut), "bot", make_outcome(sut, ok=False, skipped=True), dry_run=False) == (
        False,
        "",
    )


def test_confirm_posted_keeps_a_dry_run_single_shot(sut, mocker):
    read = mocker.patch.object(sut, "pr_state", side_effect=AssertionError("a dry run needs no lookup"))
    waits = mocker.patch.object(sut, "pause")

    assert sut.confirm_posted(make_candidate(sut), "bot", make_outcome(sut, ok=True), dry_run=True) == (True, "")
    read.assert_not_called()
    waits.assert_not_called()


def test_confirm_posted_retries_until_the_review_is_visible(sut, mocker):
    waits = mocker.patch.object(sut, "pause")
    read = mocker.patch.object(
        sut,
        "pr_state",
        side_effect=[
            make_state(sut, head="h1"),
            make_state(sut, head="h1"),
            make_state(sut, head="h1", reviewed_on_head=True),
        ],
    )

    assert sut.confirm_posted(make_candidate(sut), "bot", make_outcome(sut, ok=False), dry_run=False) == (True, "")
    assert read.call_count == 3
    assert [entry.args[0] for entry in waits.call_args_list] == list(sut.CONFIRM_WAITS_S)


def test_confirm_posted_gives_up_after_the_last_attempt(sut, mocker):
    mocker.patch.object(sut, "pause")
    read = mocker.patch.object(sut, "pr_state", return_value=make_state(sut, head="h1"))

    assert sut.confirm_posted(make_candidate(sut), "bot", make_outcome(sut, ok=False), dry_run=False) == (
        False,
        "review not visible on h1",
    )
    assert read.call_count == sut.CONFIRM_ATTEMPTS


def test_discover_checkouts_maps_only_github_remotes(sut, tmp_path, mocker):
    first = tmp_path / "openQA-a"
    second = tmp_path / "openQA-b"
    other = tmp_path / "gitlab"
    for checkout in (first, second, other):
        (checkout / ".git").mkdir(parents=True)
        (checkout / ".git" / "config").write_text("[core]\n")
    remotes = {
        str(first): "git@github.com:os-autoinst/openQA.git",
        str(second): "https://github.com/os-autoinst/openQA.git",
        str(other): "https://gitlab.com/x/y.git",
    }
    mocker.patch.object(
        sut,
        "run",
        side_effect=lambda cmd, **_kw: MagicMock(returncode=0, stdout=remotes[str(Path(cmd[2]))], stderr=""),
    )
    found = sut.discover_checkouts([tmp_path])
    assert found == {"os-autoinst/openQA": first}


def test_ensure_checkout_prefers_local_and_can_refuse_clone(sut, tmp_path):
    local = tmp_path / "local"
    assert sut.ensure_checkout("o/r", {"o/r": local}, tmp_path / "cache", allow_clone=False) == local
    cached = tmp_path / "cache" / "o-r"
    cached.mkdir(parents=True)
    assert sut.ensure_checkout("o/r", {}, tmp_path / "cache", allow_clone=False) == cached
    with pytest.raises(RuntimeError, match="no local checkout"):
        sut.ensure_checkout("o/missing", {}, tmp_path / "cache", allow_clone=False)


def test_ensure_checkout_clones_when_allowed(sut, tmp_path, mocker):
    run = mocker.patch.object(sut, "run", return_value=MagicMock(returncode=0, stderr=""))
    target = sut.ensure_checkout("o/r", {}, tmp_path / "cache", allow_clone=True)
    assert target == tmp_path / "cache" / "o-r"
    assert run.call_args.args[0][:2] == ["git", "clone"]


def test_fetch_pr_head_uses_pull_ref_and_reports_failure(sut, tmp_path, mocker):
    run = mocker.patch.object(sut, "run", return_value=MagicMock(returncode=0))
    sut.fetch_pr_head(tmp_path, 8141)
    assert "refs/pull/8141/head" in run.call_args.args[0]
    run.return_value = MagicMock(returncode=1, stderr="denied")
    with pytest.raises(RuntimeError, match="cannot fetch PR head"):
        sut.fetch_pr_head(tmp_path, 8141)


def test_review_command_opencode_resolves_relative_checkout_for_dir(sut, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cmd = sut.review_command(make_candidate(sut, number=7), Path("rel"), runner="opencode", dry_run=False)
    assert cmd[cmd.index("--dir") + 1] == str(tmp_path / "rel")


def patch_checkout(mocker, sut, *states: set[str]):
    """Wire a session to a fake checkout: head fetch, workspace snapshots and the worktree."""
    mocker.patch.object(sut, "fetch_pr_head")
    mocker.patch.object(sut, "remove_worktree")
    mocker.patch.object(sut, "create_worktree", return_value=Path("/tmp/os-autoinst-openQA-1"))
    return patch_workspace(mocker, sut, *states)


def patch_workspace(mocker, sut, *states: set[str]):
    """Answer the workspace snapshots around a session; an unchanged checkout by default."""
    if states:
        return mocker.patch.object(sut, "workspace_state", side_effect=list(states))
    return mocker.patch.object(sut, "workspace_state", return_value=set())


def fake_session(mocker, sut, *, returncode=0, pid=4242):
    """Patch Popen with a fake session that exits with returncode; returns the Popen mock."""
    popen = mocker.patch.object(sut.subprocess, "Popen")
    popen.return_value.pid = pid
    popen.return_value.returncode = returncode
    popen.return_value.wait.return_value = returncode
    return popen


def test_run_review_writes_log_and_detects_block(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    fake_session(mocker, sut)
    log = tmp_path / "logs"
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=log, timeout=5)
    assert outcome == sut.ReviewOutcome(ok=True, skipped=False, log=log / "os-autoinst-openQA-1.log")
    assert outcome.log.exists()


def test_review_withheld_detects_the_marker_and_its_reason(sut):
    output = "--- REVIEW WITHHELD (github o/r#1, claim gate refused the body: base64 blob) ---"
    assert sut.review_withheld(output) is True
    assert sut.withheld_reason(output) == "claim gate refused the body: base64 blob"
    assert sut.review_withheld("--- REVIEW SKIPPED (github o/r#1, nothing new) ---") is False
    assert sut.withheld_reason("no marker") == "claim gate refused the body"


def test_run_review_marks_a_withheld_session(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    mocker.patch.object(
        sut.subprocess,
        "Popen",
        side_effect=lambda _cmd, **kw: write_log(
            kw["stdout"], "--- REVIEW WITHHELD (github o/r#1, claim gate refused the body) ---\n"
        ),
    )
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert (outcome.ok, outcome.skipped, outcome.withheld) == (False, False, True)


def test_main_records_a_withheld_head_without_posting(sut, tmp_path, mocker, cache, capsys):
    facts = make_facts(sut, number=1)
    write_ledger(sut, cache, [])
    patch_cycle(sut, mocker, [facts], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "pause")
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut))
    withheld_log = tmp_path / "withheld.log"
    withheld_log.write_text("--- REVIEW WITHHELD (github os-autoinst/openQA#1, base64 blob) ---\n", encoding="utf-8")
    mocker.patch.object(
        sut,
        "run_review",
        return_value=sut.ReviewOutcome(ok=False, skipped=False, log=withheld_log, withheld=True),
    )
    post = mocker.patch.object(sut, "post_handover")
    code = sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs")])
    err = capsys.readouterr().err
    assert code == 0
    assert "withheld  os-autoinst/openQA#1" in err
    assert "base64 blob" in err
    assert post.call_count == 0
    assert sut.skip_record(sut.load_skips(cache / sut.SKIP_LEDGER)["os-autoinst/openQA#1"])[0] == facts.state.head


def test_review_deferred_detects_the_marker(sut):
    assert sut.review_deferred("--- REVIEW DEFERRED (github o/r#1, checks not run) ---") is True
    assert sut.review_deferred("--- REVIEW SKIPPED (github o/r#1, nothing new) ---") is False


def test_run_review_treats_a_deferred_session_as_skipped(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    mocker.patch.object(
        sut.subprocess,
        "Popen",
        side_effect=lambda _cmd, **kw: write_log(
            kw["stdout"], "--- REVIEW DEFERRED (github o/r#1, checks not run) ---\n"
        ),
    )
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert outcome.ok is True
    assert outcome.skipped is True


def test_run_review_reports_a_skipped_session(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    mocker.patch.object(
        sut.subprocess,
        "Popen",
        side_effect=lambda _cmd, **kw: write_log(kw["stdout"], "--- REVIEW SKIPPED (github o/r#1, nothing new) ---\n"),
    )
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert outcome.ok is True
    assert outcome.skipped is True


def test_run_review_dispatches_to_the_selected_runner(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    proc = fake_session(mocker, sut)
    sut.run_review(
        make_candidate(sut),
        tmp_path,
        runner="opencode",
        dry_run=True,
        model="google/gemini-3-flash-preview",
        auto=True,
        log_dir=tmp_path,
        timeout=5,
    )
    cmd = proc.call_args.args[0]
    assert cmd[:2] == ["opencode", "run"]
    assert cmd[cmd.index("--command") + 1] == "review-as-bot"
    assert proc.call_args.kwargs["cwd"] == tmp_path


def test_run_review_kills_the_group_and_records_a_timeout(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    killpg = mocker.patch.object(sut.os, "killpg")
    popen = fake_session(mocker, sut, pid=4242)
    popen.return_value.wait.side_effect = [subprocess.TimeoutExpired(["pi"], 5), 0]
    popen.return_value.returncode = -sut.signal.SIGKILL
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert killpg.call_args.args == (4242, sut.signal.SIGKILL)
    assert outcome.ok is False
    assert outcome.skipped is False
    assert "REVIEW FAILED (timeout after 5s)" in outcome.log.read_text()


def test_run_review_records_the_timeout_when_the_group_is_already_gone(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    mocker.patch.object(sut.os, "killpg", side_effect=ProcessLookupError)
    popen = fake_session(mocker, sut)
    popen.return_value.wait.side_effect = [subprocess.TimeoutExpired(["pi"], 5), 0]
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert outcome.ok is False
    assert "REVIEW FAILED (timeout after 5s)" in outcome.log.read_text()


def test_workspace_state_lists_dirty_paths_and_registered_worktrees(sut, tmp_path, fake_subprocess):
    fake_subprocess.on(["git", "-C", str(tmp_path), "status"], stdout=" M src/a.c\n?? new.py\n")
    fake_subprocess.on(
        ["git", "-C", str(tmp_path), "worktree", "list"],
        stdout=f"worktree {tmp_path}\nHEAD abc\n\nworktree /tmp/pr-1\nHEAD def\n",
    )
    assert sut.workspace_state(tmp_path) == {
        "dirty src/a.c",
        "dirty new.py",
        f"worktree {tmp_path}",
        "worktree /tmp/pr-1",
    }


@pytest.mark.parametrize("failing", ["status", "worktree"])
def test_workspace_state_raises_when_git_fails(sut, tmp_path, fake_subprocess, failing):
    for name, stdout in (("status", " M a.c\n"), ("worktree", "worktree /x\n")):
        broken = name == failing
        fake_subprocess.on(
            ["git", "-C", str(tmp_path), name],
            stdout="" if broken else stdout,
            stderr="fatal: nope\n" if broken else "",
            returncode=128 if broken else 0,
        )
    with pytest.raises(RuntimeError, match="cannot read the workspace state"):
        sut.workspace_state(tmp_path)


def test_run_review_keeps_a_checkout_that_was_already_dirty(sut, tmp_path, mocker):
    patch_checkout(mocker, sut, {"dirty src/a.c"}, {"dirty src/a.c"})
    fake_session(mocker, sut)
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert outcome.ok is True
    assert not outcome.reason


def test_run_review_fails_on_a_path_the_session_left_behind(sut, tmp_path, mocker):
    patch_checkout(mocker, sut, {"dirty src/a.c"}, {"dirty src/a.c", "dirty planted.py"})
    fake_session(mocker, sut)
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert outcome.ok is False
    assert outcome.skipped is False
    assert outcome.reason == "workspace changed: dirty planted.py"


def test_run_review_ignores_a_worktree_a_concurrent_batch_registered(sut, tmp_path, mocker):
    patch_checkout(mocker, sut, set(), {"worktree /tmp/os-autoinst-openQA-8182"})
    fake_session(mocker, sut)
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert outcome.ok is True
    assert not outcome.reason


def test_workspace_changed_ignores_a_foreign_worktree(sut):
    before = {"dirty src/a.c"}
    after = {"dirty src/a.c", "dirty planted.py", "worktree /tmp/a", "worktree /tmp/os-autoinst-openQA-1"}
    assert sut.workspace_changed(before, after, Path("/tmp/os-autoinst-openQA-1")) == [
        "dirty planted.py",
        "worktree /tmp/os-autoinst-openQA-1",
    ]


def test_run_review_fails_on_a_worktree_the_session_left_behind(sut, tmp_path, mocker):
    patch_checkout(mocker, sut, set(), {"worktree /tmp/os-autoinst-openQA-1"})
    popen = fake_session(mocker, sut)
    popen.return_value.wait.side_effect = [subprocess.TimeoutExpired(["pi"], 5), 0]
    outcome = sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert outcome.ok is False
    assert outcome.reason == "workspace changed: worktree /tmp/os-autoinst-openQA-1"


def test_run_session_kills_a_backgrounded_child_of_the_group(sut, tmp_path):
    pidfile = tmp_path / "child.pid"
    log = tmp_path / "session.log"
    with log.open("w", encoding="utf-8") as handle:
        returncode, timed_out = sut.run_session(
            ["sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"],
            cwd=tmp_path,
            env={},
            stdout=handle,
            timeout=0.5,
        )
    assert timed_out is True
    assert returncode == -sut.signal.SIGKILL
    child = int(pidfile.read_text())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        msg = f"child {child} survived the timeout"
        raise AssertionError(msg)


def test_parse_args_defaults(sut):
    args = sut.parse_args([])
    assert args.limit == sut.DEFAULT_LIMIT
    assert args.dry_run is False
    assert args.list is False
    assert args.shard is None
    assert not args.cache
    assert args.timeout == sut.DEFAULT_TIMEOUT
    assert args.include_bots is False
    assert args.recheck is False
    assert args.only_blocked is False
    assert args.runner == "pi"
    assert not args.model
    assert args.auto is False
    assert args.runner_args == []
    assert args.watch is False
    assert args.interval == sut.DEFAULT_INTERVAL


def test_parse_args_rejects_unknown_runner(sut):
    with pytest.raises(SystemExit):
        sut.parse_args(["--runner", "nope"])


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["--runner", "opencode", "--auto"], ["opencode", "run", "--dir"]),
        (["--pi-arg=--verbose"], ["pi", "--no-mcp", "--verbose"]),
        (["--runner-arg=--verbose"], ["pi", "--no-mcp", "--verbose"]),
    ],
)
def test_parse_args_runner_options_reach_the_command(sut, argv, expected, tmp_path):
    args = sut.parse_args(["--owner", "os-autoinst", *argv])
    cmd = sut.review_command(
        make_candidate(sut, number=1),
        tmp_path,
        runner=args.runner,
        dry_run=False,
        model=args.model,
        auto=args.auto,
        extra_args=args.runner_args,
    )
    assert cmd[: len(expected)] == expected


def test_main_list_prints_selection_without_reviewing(sut, mocker, capsys):
    patch_cycle(sut, mocker, [make_facts(sut, number=1)])
    run_review = mocker.patch.object(sut, "run_review")
    assert sut.main(["--owner", "os-autoinst", "--list"]) == 0
    out = capsys.readouterr().out
    assert out.split("\t")[:3] == ["os-autoinst/openQA#1", "C3", "2026-11-15"]
    run_review.assert_not_called()


def test_main_reports_nothing_owed_when_the_census_is_empty(sut, mocker, capsys):
    patch_cycle(sut, mocker, [])
    assert sut.main(["--owner", "os-autoinst", "--limit", "2"]) == 0
    assert "nothing owed for os-autoinst" in capsys.readouterr().err


def test_main_names_the_owner_scope_and_the_repos_when_nothing_is_owed(sut, mocker, capsys):
    patch_cycle(sut, mocker, [])
    assert sut.main(["--owner", "os-autoinst", "-R", "openSUSE/qem-bot", "--limit", "2"]) == 0
    assert "nothing owed for os-autoinst/*, openSUSE/qem-bot" in capsys.readouterr().err


def test_main_reports_a_census_of_prs_that_owe_nothing(sut, mocker, capsys):
    covered = make_facts(sut, reviews=[("APPROVED", "h1", "2026-11-15T00:00:00Z")])
    patch_cycle(sut, mocker, [covered])
    assert sut.main(["--owner", "os-autoinst", "--limit", "2"]) == 0
    err = capsys.readouterr().err
    assert "census: 1 open PRs, 0 owed, 0 eligible" in err
    assert "nothing owed" in err


def patch_cycle(sut, mocker, facts, *, checkouts=None):
    """Wire one cycle to a fixed census and cutoff so a test decides what the bot owes."""
    mocker.patch.object(sut, "bot_login", return_value="bot")
    mocker.patch.object(sut, "fetch_census", return_value=facts)
    mocker.patch.object(sut, "stamp_days_ago", return_value=CUTOFF)
    if checkouts is not None:
        mocker.patch.object(sut, "discover_checkouts", return_value=checkouts)


def ledger_row(sut, *, stamp=None, repo="os-autoinst/openQA", number=1, cls="C1", outcome="ok"):
    return f"{stamp or sut.stamp_now()},{repo},{number},cycle-1,{cls},2026-11-15T00:00:00Z,60,{outcome}"


def write_ledger(sut, cache, rows):
    cache.mkdir(parents=True, exist_ok=True)
    (cache / sut.WAITS_FILE).write_text("\n".join([sut.WAIT_HEADER, *rows]) + "\n", encoding="utf-8")


def review_one(sut, mocker, tmp_path, facts, *, extra=()):
    """Drive one cycle over a single census fact and return the run_review mock and the stderr."""
    patch_cycle(sut, mocker, [facts], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "pause")
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut))
    run_review = mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log="/log/1"))
    sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs"), *extra])
    return run_review


def test_review_counts_reads_the_window_from_the_ledger(sut, tmp_path):
    path = tmp_path / sut.WAITS_FILE
    path.write_text(
        "\n".join([
            sut.WAIT_HEADER,
            ledger_row(sut, number=1),
            ledger_row(sut, number=1),
            ledger_row(sut, number=2),
            ledger_row(sut, number=3, stamp="2020-01-01T00:00:00Z"),
            "junk",
            f"{sut.stamp_now()},os-autoinst/openQA,not-a-number,cycle-1,C1,2026-11-15T00:00:00Z,60",
            "",
        ])
        + "\n",
        encoding="utf-8",
    )
    counts, posted, attempts = sut.review_counts(path)
    assert counts == {("os-autoinst/openQA", 1): 2, ("os-autoinst/openQA", 2): 1}
    assert (posted, attempts) == (3, 3)


def test_review_counts_tolerates_a_missing_ledger(sut, tmp_path):
    assert sut.review_counts(tmp_path / "absent.csv") == ({}, 0, 0)


def test_main_reviews_a_pr_just_below_the_per_pr_cap(sut, tmp_path, mocker, cache):
    write_ledger(sut, cache, [ledger_row(sut, number=1) for _ in range(sut.QUOTA_PER_PR - 1)])
    run_review = review_one(sut, mocker, tmp_path, make_facts(sut, number=1))
    assert run_review.call_count == 1


def test_main_skips_a_pr_at_the_per_pr_cap(sut, tmp_path, mocker, cache, capsys):
    write_ledger(sut, cache, [ledger_row(sut, number=1) for _ in range(sut.QUOTA_PER_PR)])
    run_review = review_one(sut, mocker, tmp_path, make_facts(sut, number=1))
    err = capsys.readouterr().err
    assert run_review.call_count == 0
    assert "skip  os-autoinst/openQA#1  quota  10 reviews in 24h" in err


def test_main_does_not_count_rows_outside_the_window(sut, tmp_path, mocker, cache):
    write_ledger(sut, cache, [ledger_row(sut, stamp="2020-01-01T00:00:00Z") for _ in range(sut.QUOTA_PER_PR)])
    run_review = review_one(sut, mocker, tmp_path, make_facts(sut, number=1))
    assert run_review.call_count == 1


def test_main_does_not_let_recheck_bypass_the_cap(sut, tmp_path, mocker, cache, capsys):
    write_ledger(sut, cache, [ledger_row(sut) for _ in range(sut.QUOTA_PER_PR)])
    run_review = review_one(sut, mocker, tmp_path, make_facts(sut, number=1), extra=("--recheck",))
    assert run_review.call_count == 0
    assert "quota" in capsys.readouterr().err


def test_cycle_re_reads_the_quota_before_each_head(sut, tmp_path, mocker, cache, capsys):
    """A shard's own rows are not the only ones: another shard can exhaust the cap between heads."""
    write_ledger(sut, cache, [])
    counts = mocker.patch.object(sut, "review_counts", return_value=({}, sut.QUOTA_GLOBAL, sut.QUOTA_GLOBAL))
    run_review = review_one(sut, mocker, tmp_path, make_facts(sut, number=1))
    err = capsys.readouterr().err
    assert run_review.call_count == 0
    assert f"stop  global quota {sut.QUOTA_GLOBAL} reviews in 24h reached" in err
    assert counts.call_count >= 2


def test_main_stops_the_cycle_at_the_global_cap(sut, tmp_path, mocker, cache, capsys):
    rows = [ledger_row(sut, number=n) for n in range(1000, 1000 + sut.QUOTA_GLOBAL)]
    write_ledger(sut, cache, rows)
    run_review = review_one(sut, mocker, tmp_path, make_facts(sut, number=1))
    err = capsys.readouterr().err
    assert run_review.call_count == 0
    assert f"stop  global quota {sut.QUOTA_GLOBAL} reviews in 24h reached" in err


def test_main_reviews_a_pr_at_the_changed_lines_cap(sut, tmp_path, mocker):
    facts = make_facts(sut, number=1)
    facts = sut.PrFacts(**{**facts.__dict__, "additions": 10_000, "deletions": 10_000})
    run_review = review_one(sut, mocker, tmp_path, facts)
    assert run_review.call_count == 1


def test_main_skips_a_pr_over_the_changed_lines_cap(sut, tmp_path, mocker, capsys):
    facts = make_facts(sut, number=1)
    facts = sut.PrFacts(**{**facts.__dict__, "additions": 20_000, "deletions": 1})
    run_review = review_one(sut, mocker, tmp_path, facts)
    err = capsys.readouterr().err
    assert run_review.call_count == 0
    assert "skip  os-autoinst/openQA#1  quota  diff 20001 lines > 20000" in err


def test_main_logs_the_per_author_counts(sut, tmp_path, mocker, cache, capsys):
    write_ledger(sut, cache, [ledger_row(sut, number=1)])
    review_one(sut, mocker, tmp_path, make_facts(sut, number=1, author="okurz"))
    assert "quota  author okurz  1 review(s) in 24h" in capsys.readouterr().err


def test_facts_from_node_carries_the_diff_size(sut):
    facts = sut.facts_from_node(
        {
            "number": 1,
            "repository": {"nameWithOwner": "os-autoinst/openQA"},
            "additions": 30,
            "deletions": 12,
        },
        "bot",
    )
    assert facts.changed_lines == 42


def test_create_worktree_adds_a_detached_worktree_at_the_fetched_head(sut, tmp_path, fake_subprocess):
    fake_subprocess.on(["git", "-C", str(tmp_path), "worktree", "add"], stdout="")
    cand = sut.Candidate("os-autoinst/openQA", 7, "A change", "okurz", "2026-01-01T00:00:00Z")
    path = sut.create_worktree(tmp_path, cand)
    assert path == Path("/tmp/os-autoinst-openQA-7")
    assert fake_subprocess.commands(["git", "-C", str(tmp_path), "worktree", "add"])[0][-2:] == [
        str(path),
        "FETCH_HEAD",
    ]


def test_create_worktree_clears_a_leftover_path_first(sut, tmp_path, fake_subprocess, mocker):
    stale = tmp_path / "os-autoinst-openQA-7"
    stale.mkdir()
    cand = sut.Candidate("os-autoinst/openQA", 7, "A change", "okurz", "2026-01-01T00:00:00Z")
    fake_subprocess.on(["git", "-C", str(tmp_path), "worktree"], stdout="")
    remove = mocker.patch.object(sut, "remove_worktree")
    sut.create_worktree(tmp_path, cand, root=tmp_path)
    remove.assert_called_once_with(tmp_path, stale)


def test_create_worktree_reports_a_git_failure(sut, tmp_path, fake_subprocess):
    fake_subprocess.on(["git", "-C", str(tmp_path), "worktree", "add"], stderr="no such ref", returncode=128)
    cand = sut.Candidate("os-autoinst/openQA", 7, "A change", "okurz", "2026-01-01T00:00:00Z")
    with pytest.raises(RuntimeError, match="cannot create a worktree for #7: no such ref"):
        sut.create_worktree(tmp_path, cand)


def test_remove_worktree_unregisters_and_deletes_the_directory(sut, tmp_path, fake_subprocess):
    path = tmp_path / "os-autoinst-openQA-7"
    path.mkdir()
    (path / "planted.py").write_text("x\n", encoding="utf-8")
    fake_subprocess.on(["git", "-C", str(tmp_path), "worktree", "remove"], stdout="")
    fake_subprocess.on(["git", "-C", str(tmp_path), "rev-parse"], stdout=f"{tmp_path}/.git\n")
    fake_subprocess.on(["git", "-C", str(tmp_path), "worktree", "prune"], stdout="")
    sut.remove_worktree(tmp_path, path)
    assert fake_subprocess.commands(["git", "-C", str(tmp_path), "worktree", "remove"])[0][:6] == [
        "git",
        "-C",
        str(tmp_path),
        "worktree",
        "remove",
        "--force",
    ]
    assert not path.exists()


def test_remove_worktree_tolerates_a_path_that_is_already_gone(sut, tmp_path, fake_subprocess):
    fake_subprocess.on(["git", "-C", str(tmp_path), "worktree"], stdout="")
    fake_subprocess.on(["git", "-C", str(tmp_path), "rev-parse"], stdout=f"{tmp_path}/.git\n")
    sut.remove_worktree(tmp_path, tmp_path / "gone")
    assert not (tmp_path / "gone").exists()


def test_remove_worktree_drops_a_registration_the_session_locked(sut, tmp_path, fake_subprocess):
    path = tmp_path / "os-autoinst-openQA-7"
    path.mkdir()
    common = tmp_path / ".git"
    admin = common / "worktrees" / path.name
    admin.mkdir(parents=True)
    fake_subprocess.on(["git", "-C", str(tmp_path), "worktree"], stdout="")
    fake_subprocess.on(["git", "-C", str(tmp_path), "rev-parse"], stdout=f"{common}\n")
    sut.remove_worktree(tmp_path, path)
    assert not path.exists()
    assert not admin.exists()
    assert fake_subprocess.commands(["git", "-C", str(tmp_path), "worktree", "remove"])[0][:7] == [
        "git",
        "-C",
        str(tmp_path),
        "worktree",
        "remove",
        "--force",
        "--force",
    ]


def test_remove_worktree_keeps_going_when_git_cannot_name_its_directory(sut, tmp_path, fake_subprocess):
    fake_subprocess.on(["git", "-C", str(tmp_path), "worktree"], stdout="")
    fake_subprocess.on(["git", "-C", str(tmp_path), "rev-parse"], stderr="fatal\n", returncode=128)
    sut.remove_worktree(tmp_path, tmp_path / "gone")
    assert fake_subprocess.commands(["git", "-C", str(tmp_path), "worktree", "prune"])


def test_run_review_hands_the_worktree_to_the_session(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    popen = fake_session(mocker, sut)
    sut.run_review(make_candidate(sut, number=1), tmp_path, dry_run=True, log_dir=tmp_path, timeout=5)
    assert popen.call_args.kwargs["env"]["REVIEW_BOT_WORKTREE"] == "/tmp/os-autoinst-openQA-1"


def test_run_review_removes_the_worktree_after_the_session(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    fake_session(mocker, sut)
    remove = mocker.patch.object(sut, "remove_worktree")
    sut.run_review(make_candidate(sut, number=1), tmp_path, dry_run=True, log_dir=tmp_path, timeout=5)
    remove.assert_called_once_with(tmp_path, Path("/tmp/os-autoinst-openQA-1"))


def test_run_review_removes_the_worktree_after_a_timeout(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    mocker.patch.object(sut.os, "killpg")
    popen = fake_session(mocker, sut)
    popen.return_value.wait.side_effect = [subprocess.TimeoutExpired(["pi"], 5), 0]
    remove = mocker.patch.object(sut, "remove_worktree")
    sut.run_review(make_candidate(sut, number=1), tmp_path, dry_run=True, log_dir=tmp_path, timeout=5)
    remove.assert_called_once_with(tmp_path, Path("/tmp/os-autoinst-openQA-1"))


def test_runner_env_carries_the_worktree_only_when_given(sut, tmp_path):
    assert "REVIEW_BOT_WORKTREE" not in sut.runner_env(dry_run=True, out_dir=tmp_path)
    env = sut.runner_env(dry_run=True, out_dir=tmp_path, worktree=tmp_path / "wt")
    assert env["REVIEW_BOT_WORKTREE"] == str(tmp_path / "wt")


def handover_fixture(directory, *, event="APPROVE", body="", inline=None, replies=None):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "gate.json").write_text(json.dumps({"event": event, "body": body}), encoding="utf-8")
    (directory / "inline.json").write_text(json.dumps(inline or []), encoding="utf-8")
    (directory / "replies.json").write_text(json.dumps(replies or []), encoding="utf-8")
    return directory


def test_read_handover_loads_the_verdict_body_and_comments(sut, tmp_path):
    handover_fixture(
        tmp_path,
        body="A finding.",
        inline=[{"path": "t/01.t", "line": 3, "body": "inline"}],
        replies=[{"id": 7, "body": "reply"}],
    )
    handover = sut.read_handover(make_candidate(sut), tmp_path)
    assert handover.event == "APPROVE"
    assert handover.body == "A finding."
    assert handover.inline == ({"path": "t/01.t", "line": 3, "body": "inline"},)
    assert handover.replies == ({"id": 7, "body": "reply"},)


def test_read_handover_tolerates_missing_comment_files(sut, tmp_path):
    (tmp_path / "gate.json").write_text(json.dumps({"event": "COMMENT"}), encoding="utf-8")
    handover = sut.read_handover(make_candidate(sut), tmp_path)
    assert handover.inline == ()
    assert not handover.body


def test_read_handover_refuses_a_missing_gate(sut, tmp_path):
    with pytest.raises(RuntimeError, match="no usable handover"):
        sut.read_handover(make_candidate(sut), tmp_path)


def test_read_handover_refuses_a_broken_gate(sut, tmp_path):
    (tmp_path / "gate.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="no usable handover"):
        sut.read_handover(make_candidate(sut), tmp_path)


def test_read_handover_refuses_an_unknown_verdict(sut, tmp_path):
    (tmp_path / "gate.json").write_text(json.dumps({"event": "MERGE"}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="names no valid verdict: MERGE"):
        sut.read_handover(make_candidate(sut), tmp_path)


def test_gate_args_point_at_every_handover_file(sut, tmp_path):
    args = sut.gate_args(make_candidate(sut, number=7), tmp_path, "APPROVE")
    assert args[1].endswith("verify-review-claims.py")
    assert "--event" in args
    assert args[args.index("--event") + 1] == "APPROVE"
    assert "--scan-injection" in args
    assert "--strict-evidence" in args
    for name in ("draft.md", "report.md", "threads.json", "replies.json", "inline.json", "evidence.log"):
        assert str(tmp_path / name) in args
    assert args[-1] == "--json"


def test_revalidate_reports_the_gate_error(sut, tmp_path, mocker):
    handover = sut.Handover(tmp_path, "APPROVE", "", (), ())
    mocker.patch.object(sut, "run", return_value=MagicMock(returncode=1, stdout="ERROR hit\n", stderr=""))
    ok, message = sut.revalidate(make_candidate(sut), handover)
    assert ok is False
    assert "ERROR hit" in message


def test_revalidate_returns_the_composed_body(sut, tmp_path, mocker):
    handover = sut.Handover(tmp_path, "COMMENT", "", (), ())
    mocker.patch.object(
        sut, "run", return_value=MagicMock(returncode=0, stdout=json.dumps({"body": "composed"}), stderr="")
    )
    assert sut.revalidate(make_candidate(sut), handover) == (True, "composed")


def test_reply_args_address_the_thread(sut):
    args = sut.reply_args(make_candidate(sut, number=7), {"id": 5, "body": "Still open."})
    assert args[:4] == [sut.gh_as_bot(), "api", "-X", "POST"]
    assert args[4] == "repos/os-autoinst/openQA/pulls/7/comments/5/replies"
    assert args[5:] == ["-f", "body=Still open."]


def test_reply_args_edit_the_bots_own_comment(sut):
    args = sut.reply_args(make_candidate(sut, number=7), {"id": 5, "comment": 99, "body": "Still open."})
    assert args[:4] == [sut.gh_as_bot(), "api", "-X", "PATCH"]
    assert args[4] == "repos/os-autoinst/openQA/pulls/comments/99"
    assert args[5:] == ["-f", "body=Still open."]


def test_reply_landed_reads_the_edited_comment(sut, mocker):
    run = mocker.patch.object(sut, "run", return_value=MagicMock(returncode=0, stdout="99\n", stderr=""))

    assert sut.reply_landed(make_candidate(sut, number=7), {"id": 5, "comment": 99}) is True
    assert run.call_args.args[0][2] == "repos/os-autoinst/openQA/pulls/comments/99"


def test_review_payload_carries_the_inline_comments(sut):
    payload = sut.review_payload(
        make_candidate(sut, number=7),
        "REQUEST_CHANGES",
        "A body.",
        ({"path": "t/01.t", "line": 3, "body": "inline"},),
    )
    assert payload[:5] == [sut.gh_as_bot(), "api", "-X", "POST", "repos/os-autoinst/openQA/pulls/7/reviews"]
    assert "event=REQUEST_CHANGES" in payload
    assert "body=A body." in payload
    assert "comments[][path]=t/01.t" in payload
    assert "comments[][line]=3" in payload
    assert "comments[][body]=inline" in payload


def test_review_payload_leaves_out_an_empty_body(sut):
    payload = sut.review_payload(make_candidate(sut), "APPROVE", "", ())
    assert "body=" not in " ".join(payload)


def test_post_handover_refuses_a_rejected_draft(sut, tmp_path, mocker):
    handover = sut.Handover(tmp_path, "APPROVE", "", (), ({"id": 5, "body": "x"}))
    mocker.patch.object(sut, "revalidate", return_value=(False, "injection attempt in PR body"))
    command = mocker.patch.object(sut, "run")
    ok, reason = sut.post_handover(make_candidate(sut), handover)
    assert ok is False
    assert "claim gate rejected the handover" in reason
    command.assert_not_called()


def test_post_handover_posts_replies_before_one_review(sut, tmp_path, mocker):
    handover = sut.Handover(
        tmp_path, "REQUEST_CHANGES", "", ({"path": "a", "line": 1, "body": "b"},), ({"id": 5, "body": "x"},)
    )
    mocker.patch.object(sut, "revalidate", return_value=(True, "composed body"))
    command = mocker.patch.object(sut, "run", return_value=MagicMock(returncode=0, stdout="", stderr=""))
    assert sut.post_handover(make_candidate(sut), handover) == (True, "")
    assert "replies" in " ".join(command.call_args_list[0].args[0])
    assert command.call_args.args[0][4].endswith("/reviews")


def test_post_handover_aborts_before_the_review_when_a_reply_did_not_land(sut, tmp_path, mocker):
    handover = sut.Handover(tmp_path, "COMMENT", "", (), ({"id": 5, "body": "x"},))
    mocker.patch.object(sut, "revalidate", return_value=(True, "body"))
    mocker.patch.object(sut, "reply_landed", return_value=False)
    command = mocker.patch.object(sut, "run", return_value=MagicMock(returncode=1, stdout="", stderr="502"))
    ok, reason = sut.post_handover(make_candidate(sut), handover)
    assert ok is False
    assert "reply 5 did not land" in reason
    assert command.call_count == 1


def test_post_handover_accepts_a_reply_that_landed_despite_the_error(sut, tmp_path, mocker):
    handover = sut.Handover(tmp_path, "COMMENT", "", (), ({"id": 5, "body": "x"},))
    mocker.patch.object(sut, "revalidate", return_value=(True, "body"))
    mocker.patch.object(sut, "reply_landed", return_value=True)
    command = mocker.patch.object(sut, "run", return_value=MagicMock(returncode=1, stdout="", stderr="502"))
    ok, reason = sut.post_handover(make_candidate(sut), handover)
    assert ok is False
    assert "review post failed" in reason
    assert command.call_count == 2


def graphql_pull(*reviews: object, head: str = "h1"):
    return {"data": {"repository": {"pullRequest": {"headRefOid": head, "reviews": {"nodes": list(reviews)}}}}}


def bot_block(node="R1", commit="old", state="CHANGES_REQUESTED", *, author=True):
    return {"id": node, "state": state, "commit": {"oid": commit}, "viewerDidAuthor": author}


def test_stale_blocks_keep_only_the_bots_blocks_on_older_commits(sut):
    pull = {
        "headRefOid": "h1",
        "reviews": {
            "nodes": [
                bot_block("R1", "old"),
                bot_block("R2", "h1"),
                bot_block("R3", "old", state="COMMENTED"),
                bot_block("R4", "old", author=False),
            ]
        },
    }

    assert [review["id"] for review in sut.stale_blocks(pull)] == ["R1"]


def test_dismiss_superseded_dismisses_the_blocks_on_older_commits(sut, mocker):
    run = mocker.patch.object(sut, "run")
    run.side_effect = [
        MagicMock(
            returncode=0, stderr="", stdout=json.dumps(graphql_pull(bot_block("R1", "old"), bot_block("R2", "h1")))
        ),
        MagicMock(returncode=0, stderr="", stdout=json.dumps({"data": {}})),
    ]

    assert sut.dismiss_superseded(make_candidate(sut, number=7)) == []
    assert run.call_count == 2
    mutation = run.call_args_list[1].args[0]
    assert "dismissPullRequestReview" in mutation[4]
    assert "review=R1" in mutation
    assert "message=Lifted as superseded: this review judges old, the head h1 carries a newer verdict." in mutation
    assert run.call_args_list[0].kwargs["env"] is None
    assert run.call_args_list[1].kwargs["env"]["REVIEW_BOT_POST"] == "1"


def test_dismiss_superseded_reports_an_unreadable_pull(sut, mocker):
    mocker.patch.object(sut, "run", return_value=MagicMock(returncode=1, stderr="boom", stdout=""))

    assert sut.dismiss_superseded(make_candidate(sut)) == ["cannot read the reviews: boom"]


def test_dismiss_superseded_reports_a_refused_dismissal(sut, mocker):
    run = mocker.patch.object(sut, "run")
    run.side_effect = [
        MagicMock(returncode=0, stderr="", stdout=json.dumps(graphql_pull(bot_block("R1", "old")))),
        MagicMock(returncode=0, stderr="", stdout=json.dumps({"errors": [{"message": "no write"}]})),
    ]

    assert sut.dismiss_superseded(make_candidate(sut)) == ["dismiss R1 failed: no write"]


def test_confirm_posted_reports_a_block_it_could_not_lift(sut, mocker, capsys):
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, reviewed_on_head=True))
    mocker.patch.object(sut, "dismiss_superseded", return_value=["cannot read the reviews: boom"])

    assert sut.confirm_posted(
        make_candidate(sut, number=7), "os-autoinst-review", make_outcome(sut, ok=True), dry_run=False
    ) == (True, "")
    assert "warn os-autoinst/openQA#7: cannot read the reviews: boom" in capsys.readouterr().out


def test_confirm_posted_lifts_the_blocks_of_the_previous_heads(sut, mocker):
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, reviewed_on_head=True))
    dismiss = mocker.patch.object(sut, "dismiss_superseded", return_value=[])

    assert sut.confirm_posted(
        make_candidate(sut, number=7), "os-autoinst-review", make_outcome(sut, ok=True), dry_run=False
    ) == (True, "")
    assert dismiss.call_args.args[0].number == 7


def test_reply_landed_reads_the_thread(sut, mocker):
    mocker.patch.object(sut, "run", return_value=MagicMock(returncode=0, stdout="99\n", stderr=""))
    assert sut.reply_landed(make_candidate(sut), {"id": 5}) is True
    mocker.patch.object(sut, "run", return_value=MagicMock(returncode=0, stdout="", stderr=""))
    assert sut.reply_landed(make_candidate(sut), {"id": 5}) is False


def test_post_from_host_is_the_bwrap_runner_outside_a_dry_run(sut):
    assert sut.post_from_host(argparse.Namespace(runner="bwrap", dry_run=False, no_post=False)) is True
    assert sut.post_from_host(argparse.Namespace(runner="bwrap", dry_run=True, no_post=False)) is False
    assert sut.post_from_host(argparse.Namespace(runner="pi", dry_run=False, no_post=False)) is False
    assert sut.post_from_host(argparse.Namespace(runner="bwrap", dry_run=False, no_post=True)) is False


def test_handover_mode_covers_the_sandbox_and_the_no_post_run(sut):
    assert sut.handover_mode(argparse.Namespace(runner="bwrap", dry_run=False, no_post=False)) is True
    assert sut.handover_mode(argparse.Namespace(runner="bwrap", dry_run=True, no_post=False)) is False
    assert sut.handover_mode(argparse.Namespace(runner="pi", dry_run=True, no_post=True)) is True


def test_review_candidate_posts_a_validated_handover(sut, tmp_path, mocker):
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log=tmp_path / "1.log"))
    mocker.patch.object(sut, "read_handover", return_value=sut.Handover(tmp_path, "APPROVE", "", (), ()))
    post = mocker.patch.object(sut, "post_handover", return_value=(True, ""))
    mocker.patch.object(sut, "confirm_posted", return_value=(True, ""))
    args = review_args()
    args.runner = "bwrap"
    ok = sut.review_candidate(
        make_candidate(sut),
        make_state(sut),
        ("C1", CUTOFF),
        args=args,
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips={},
        cache=tmp_path,
    )
    assert ok is True
    post.assert_called_once()


def test_review_candidate_reports_a_failed_post(sut, tmp_path, mocker, capsys):
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log=tmp_path / "1.log"))
    mocker.patch.object(sut, "read_handover", return_value=sut.Handover(tmp_path, "APPROVE", "", (), ()))
    mocker.patch.object(sut, "post_handover", return_value=(False, "reply 5 did not land"))
    mocker.patch.object(sut, "confirm_posted", side_effect=AssertionError("nothing to confirm"))
    args = review_args()
    args.runner = "bwrap"
    ok = sut.review_candidate(
        make_candidate(sut),
        make_state(sut),
        ("C1", CUTOFF),
        args=args,
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips={},
        cache=tmp_path,
    )
    assert ok is False
    assert "reply 5 did not land" in capsys.readouterr().err


def test_review_candidate_reports_a_rejected_handover(sut, tmp_path, mocker, capsys):
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log=tmp_path / "1.log"))
    mocker.patch.object(sut, "read_handover", side_effect=RuntimeError("no usable handover for #1"))
    mocker.patch.object(sut, "confirm_posted", side_effect=AssertionError("nothing to confirm"))
    args = review_args()
    args.runner = "bwrap"
    ok = sut.review_candidate(
        make_candidate(sut),
        make_state(sut),
        ("C1", CUTOFF),
        args=args,
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips={},
        cache=tmp_path,
    )
    assert ok is False
    assert "no usable handover" in capsys.readouterr().err


def test_review_command_asks_the_session_for_a_handover(sut, tmp_path):
    cmd = sut.review_command(
        make_candidate(sut, number=7),
        tmp_path,
        runner="bwrap",
        dry_run=False,
        out_dir=tmp_path,
        worktree=tmp_path / "wt",
        handover=tmp_path / "handover",
    )
    assert cmd[-1].endswith(
        f"/review-as-bot https://github.com/os-autoinst/openQA/pull/7 --handover {tmp_path / 'handover'} --no-test-run"
    )


def test_runner_env_keeps_the_write_gate_closed_for_a_handover(sut, tmp_path):
    env = sut.runner_env(dry_run=False, out_dir=tmp_path, handover=tmp_path / "handover")
    assert "REVIEW_BOT_POST" not in env
    assert env["REVIEW_BOT_REPORT"] == str(tmp_path / "handover" / "report.md")


def test_run_review_prepares_the_handover_directory(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    popen = fake_session(mocker, sut)
    sut.run_review(
        make_candidate(sut, number=2),
        tmp_path,
        runner="bwrap",
        dry_run=False,
        log_dir=tmp_path,
        timeout=5,
        handover=True,
    )
    handover = tmp_path / "os-autoinst-openQA-2"
    assert handover.is_dir()
    assert popen.call_args.kwargs["env"].get("REVIEW_BOT_POST") is None
    assert "--handover" in popen.call_args.args[0][-1]


def test_run_review_does_not_prepare_a_handover_in_a_dry_run(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    fake_session(mocker, sut)
    sut.run_review(
        make_candidate(sut, number=2),
        tmp_path,
        runner="bwrap",
        dry_run=True,
        log_dir=tmp_path,
        timeout=5,
        handover=False,
    )
    assert not (tmp_path / "os-autoinst-openQA-2").exists()


@pytest.mark.parametrize(
    ("spec", "repos", "expected"),
    [
        ("os-autoinst/openQA#7", [], ("os-autoinst/openQA", 7)),
        ("7", ["os-autoinst/openQA"], ("os-autoinst/openQA", 7)),
    ],
)
def test_parse_pr_spec_accepts_both_forms(sut, spec, repos, expected):
    assert sut.parse_pr_spec(spec, repos) == expected


@pytest.mark.parametrize(("spec", "repos"), [("7", []), ("7", ["a/b", "c/d"]), ("os-autoinst/openQA#x", [])])
def test_parse_pr_spec_refuses_an_ambiguous_or_broken_value(sut, spec, repos):
    with pytest.raises(ValueError, match="--pr"):
        sut.parse_pr_spec(spec, repos)


def test_facts_for_pr_reads_one_pull_request(sut, fake_subprocess):
    view = {
        "number": 7,
        "title": "A change",
        "author": {"login": "okurz"},
        "isDraft": False,
        "createdAt": "2026-11-01T00:00:00Z",
        "updatedAt": "2026-11-02T00:00:00Z",
        "headRefOid": "abc1234",
        "additions": 10,
        "deletions": 2,
        "reviews": [{"author": {"login": "os-autoinst-review"}, "state": "APPROVED", "commit": {"oid": "abc1234"}}],
        "commits": [{"committedDate": "2026-11-01T12:00:00Z"}],
    }
    fake_subprocess.on([sut.gh_as_bot(), "pr", "view"], stdout=json.dumps(view))
    facts = sut.facts_for_pr("os-autoinst/openQA", 7, "os-autoinst-review")
    assert facts.number == 7
    assert facts.head == "abc1234"
    assert facts.additions == 10
    assert facts.changed_lines == 12
    assert facts.bot_reviews == (sut.BotReview("APPROVED", "abc1234", ""),)


def test_facts_for_pr_reports_a_read_failure(sut, fake_subprocess):
    fake_subprocess.on([sut.gh_as_bot(), "pr", "view"], stderr="not found", returncode=1)
    with pytest.raises(RuntimeError, match="cannot read os-autoinst/openQA#7: not found"):
        sut.facts_for_pr("os-autoinst/openQA", 7, "bot")


def test_main_reviews_a_fixed_sample_without_the_census(sut, tmp_path, mocker, capsys):
    mocker.patch.object(sut, "bot_login", return_value="bot")
    mocker.patch.object(sut, "fetch_census", side_effect=AssertionError("a sample needs no census"))
    mocker.patch.object(sut, "facts_for_pr", return_value=make_facts(sut, number=7))
    mocker.patch.object(sut, "discover_checkouts", return_value={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut))
    run_review = mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log="/log/1"))
    code = sut.main(["--pr", "os-autoinst/openQA#7", "--dry-run", "--log-dir", str(tmp_path / "logs")])
    assert code == 0
    assert run_review.call_count == 1
    assert "1 sample PR(s), mode=dry-run" in capsys.readouterr().err


def test_main_reports_a_sample_it_cannot_read(sut, mocker, capsys):
    mocker.patch.object(sut, "bot_login", return_value="bot")
    mocker.patch.object(sut, "facts_for_pr", side_effect=RuntimeError("504"))
    assert sut.main(["--pr", "os-autoinst/openQA#7"]) == 1
    assert "cannot read the sample: 504" in capsys.readouterr().err


def test_main_requires_a_scope(sut, mocker, capsys):
    mocker.patch.object(sut, "infer_owner", return_value="")
    assert sut.main([]) == 2
    assert "give --owner" in capsys.readouterr().err


def test_main_reports_a_census_failure_without_a_traceback(sut, mocker, capsys):
    mocker.patch.object(sut, "bot_login", return_value="bot")
    mocker.patch.object(sut, "fetch_census", side_effect=RuntimeError("gh down"))
    assert sut.main(["--owner", "os-autoinst"]) == 1
    assert "census failed: gh down" in capsys.readouterr().err


def test_main_runs_each_selected_pr(sut, tmp_path, mocker, capsys):
    patch_cycle(
        sut,
        mocker,
        [make_facts(sut, number=1), make_facts(sut, number=2)],
        checkouts={"os-autoinst/openQA": tmp_path},
    )
    mocker.patch.object(sut, "pause")
    mocker.patch.object(
        sut,
        "pr_state",
        side_effect=[make_state(sut, reviewed_on_head=True), *[make_state(sut)] * sut.CONFIRM_ATTEMPTS],
    )
    run_review = mocker.patch.object(
        sut,
        "run_review",
        side_effect=[make_outcome(sut, ok=True, log="/log/1"), make_outcome(sut, ok=False, log="/log/2")],
    )
    code = sut.main(["--owner", "os-autoinst", "--limit", "2", "--log-dir", str(tmp_path / "logs")])
    assert code == 1
    assert run_review.call_count == 2
    assert "done: 1 ok, 1 failed" in capsys.readouterr().err


def test_main_counts_a_posted_review_after_a_timeout_as_ok(sut, tmp_path, mocker, capsys):
    patch_cycle(sut, mocker, [make_facts(sut)], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=False, log="/log/1"))
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, reviewed_on_head=True))
    code = sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs")])
    assert code == 0
    assert "done: 1 ok, 0 failed" in capsys.readouterr().err


def test_main_counts_a_skipped_session_as_ok_and_records_the_head(sut, tmp_path, mocker, capsys):
    patch_cycle(sut, mocker, [make_facts(sut, head="abc123")], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, skipped=True, log="/log/1"))
    mocker.patch.object(sut, "head_runs", return_value=[{"name": "ci", "status": "completed", "conclusion": "success"}])
    mocker.patch.object(sut, "pr_state", side_effect=AssertionError("a skip needs no API lookup"))
    code = sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs")])
    assert code == 0
    assert "skip  os-autoinst/openQA#1" in capsys.readouterr().err
    recorded = sut.load_skips(tmp_path / "cache" / "skipped.json")["os-autoinst/openQA#1"]
    assert sut.skip_record(recorded)[0] == "abc123"


def test_main_marks_an_unposted_session_as_failed(sut, tmp_path, mocker, capsys):
    patch_cycle(sut, mocker, [make_facts(sut)], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "pause")
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log="/log/1"))
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut))
    code = sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs")])
    assert code == 1
    assert "done: 0 ok, 1 failed" in capsys.readouterr().err


def test_main_forces_comment_when_the_bot_already_requested_changes(sut, tmp_path, mocker):
    blocked = make_facts(
        sut,
        updated="2026-11-20T00:00:00Z",
        human="2026-11-20T00:00:00Z",
        reviews=[("CHANGES_REQUESTED", "h1", "2026-11-15T00:00:00Z")],
    )
    patch_cycle(sut, mocker, [blocked], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, reviewed_on_head=True))
    run_review = mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log="/log/1"))
    sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs")])
    assert run_review.call_args.kwargs["comment_only"] is True


def test_main_reviews_a_new_head_for_a_new_verdict(sut, tmp_path, mocker):
    moved = make_facts(sut, reviews=[("CHANGES_REQUESTED", "old", "2026-11-01T00:00:00Z")])
    patch_cycle(sut, mocker, [moved], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "pause")
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, has_bot_block=True))
    run_review = mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log="/log/1"))
    sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs")])
    assert run_review.call_args.kwargs["comment_only"] is False


def test_main_rejects_watch_with_list(sut, capsys):
    assert sut.main(["--owner", "os-autoinst", "--watch", "--list"]) == 2
    assert "--watch and --list" in capsys.readouterr().err


def test_main_watch_runs_cycles_until_interrupted(sut, mocker):
    run_cycle = mocker.patch.object(sut, "run_cycle", return_value=0)
    mocker.patch.object(sut, "pause", side_effect=KeyboardInterrupt)
    assert sut.main(["--owner", "os-autoinst", "--watch"]) == 130
    assert run_cycle.call_count == 1


def test_main_watch_uses_a_fresh_log_dir_per_cycle(sut, tmp_path, mocker):
    seen = []
    mocker.patch.object(sut, "run_cycle", side_effect=lambda args: seen.append(args.log_dir))
    mocker.patch.object(sut, "pause", side_effect=[None, KeyboardInterrupt])
    assert sut.main(["--owner", "os-autoinst", "--watch", "--log-dir", str(tmp_path)]) == 130
    assert len(seen) == 2
    assert seen[0] != seen[1]
    assert all(Path(path).parent == tmp_path for path in seen)


def test_main_watch_survives_a_failed_cycle(sut, mocker, capsys):
    run_cycle = mocker.patch.object(sut, "run_cycle", side_effect=[ValueError("bad payload"), 0])
    mocker.patch.object(sut, "pause", side_effect=[None, KeyboardInterrupt])
    assert sut.main(["--owner", "os-autoinst", "--watch"]) == 130
    assert run_cycle.call_count == 2
    assert "cycle failed: bad payload" in capsys.readouterr().err


def test_runner_env_grants_post_for_live_runs(sut, monkeypatch, tmp_path):
    monkeypatch.delenv("REVIEW_BOT_POST", raising=False)
    assert sut.runner_env(dry_run=False, out_dir=tmp_path)["REVIEW_BOT_POST"] == "1"


def test_runner_env_keeps_the_write_gate_closed_for_dry_runs(sut, monkeypatch, tmp_path):
    monkeypatch.setenv("REVIEW_BOT_POST", "1")
    assert "REVIEW_BOT_POST" not in sut.runner_env(dry_run=True, out_dir=tmp_path)


def test_run_review_passes_post_env_only_for_live_runs(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    proc = fake_session(mocker, sut)
    sut.run_review(make_candidate(sut), tmp_path, dry_run=True, log_dir=tmp_path, timeout=5)
    assert "REVIEW_BOT_POST" not in proc.call_args.kwargs["env"]
    sut.run_review(make_candidate(sut), tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert proc.call_args.kwargs["env"]["REVIEW_BOT_POST"] == "1"


def test_select_owed_holds_the_reserves_back_from_a_flood_of_urgent_work(sut):
    moved = [("CHANGES_REQUESTED", "old", "2026-11-01T00:00:00Z")]
    quiet = [("APPROVED", "h1", "2026-11-01T00:00:00Z")]
    facts = [make_facts(sut, number=n, reviews=moved) for n in range(1, 7)]
    facts.extend(
        make_facts(sut, number=n, updated="2026-11-20T00:00:00Z", human="2026-11-20T00:00:00Z", reviews=quiet)
        for n in range(10, 18)
    )
    facts.extend((
        make_facts(sut, number=30, created="2026-11-10T00:00:00Z"),
        make_facts(sut, number=40, created="2026-08-19T00:00:00Z"),
    ))
    candidates, owed = sut.owed_work(facts, "os-autoinst-review", skips={}, cutoff=CUTOFF)
    selected = [cand.number for cand in sut.select_owed(candidates, owed, 12)]
    assert len(selected) == 12
    assert selected[-2:] == [30, 40]


def test_latency_targets_are_pinned(sut):
    assert sut.LATENCY_TARGETS == {"C1": 3600.0, "C2": 14400.0, "C3": 86400.0}
    assert pytest.approx(2.0) == sut.C4_PER_CYCLE
    assert sut.WAIT_RETENTION_DAYS == 7


def wait_row(sut, seconds, *, cycle="c", class_name="C1", stamp="2026-11-25T00:00:00Z"):
    return sut.Wait(stamp, cycle, class_name, seconds)


def test_breaches_names_the_classes_that_miss_a_target(sut):
    waits = [
        wait_row(sut, 7200.0),
        wait_row(sut, 600.0, class_name="C2"),
        wait_row(sut, 30.0, class_name="C4"),
    ]
    assert sut.breaches(waits) == ["C1 max wait 2h exceeds 1h", "C4 serves 1.0 per cycle, target 2"]


def test_breaches_holds_when_every_class_meets_its_target(sut):
    waits = [
        wait_row(sut, 3600.0),
        wait_row(sut, 14400.0, class_name="C2"),
        wait_row(sut, 86400.0, class_name="C3"),
        *(wait_row(sut, 60.0, class_name="C4", cycle=f"cycle-{index % 2}") for index in range(4)),
    ]
    assert sut.breaches(waits) == []


def test_breaches_refuses_to_pass_an_empty_sample(sut):
    assert sut.breaches([]) == ["no ledger rows in the retention window"]


def write_wait_ledger(path: Path, *rows: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    ledger = "# v2 stamp,repo,number,cycle,class,owed_since,wait_seconds\n" + "\n".join(rows) + "\n"
    path.write_text(ledger, encoding="utf-8")


def test_main_latency_report_fails_on_a_breach(sut, cache, capsys, mocker):
    mocker.patch.object(sut, "stamp_days_ago", return_value="2026-11-20T00:00:00Z")
    write_wait_ledger(
        cache / "waits.csv",
        "2026-11-25T00:00:00Z,os-autoinst/openQA,7779,cycle-1,C1,2026-11-20T00:00:00Z,432000",
    )
    assert sut.main(["--latency-report"]) == 1
    err = capsys.readouterr().err
    assert "waits 7d: C1 max 5d" in err
    assert "breach: C1 max wait 5d exceeds 1h" in err


def test_main_latency_report_passes_a_sample_within_targets(sut, cache, capsys, mocker):
    mocker.patch.object(sut, "stamp_days_ago", return_value="2026-11-20T00:00:00Z")
    write_wait_ledger(
        cache / "waits.csv",
        "2026-11-25T00:00:00Z,os-autoinst/openQA,1,cycle-1,C1,2026-11-25T00:00:00Z,60",
        "2026-11-25T00:00:00Z,os-autoinst/openQA,2,cycle-1,C4,2026-11-25T00:00:00Z,60",
        "2026-11-25T00:00:00Z,os-autoinst/openQA,3,cycle-1,C4,2026-11-25T00:00:00Z,60",
    )
    assert sut.main(["--latency-report"]) == 0
    assert "breach" not in capsys.readouterr().err


def test_main_latency_report_rejects_a_watch_run(sut, capsys):
    assert sut.main(["--latency-report", "--watch"]) == 2
    assert "--latency-report cannot be combined" in capsys.readouterr().err


def test_main_reports_the_latency_after_a_cycle(sut, tmp_path, mocker, capsys):
    patch_cycle(sut, mocker, [make_facts(sut)], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log="/log/1"))
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, reviewed_on_head=True))
    sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs")])
    err = capsys.readouterr().err
    assert "waits 7d: C1 none" in err
    assert "C3 max" in err


def test_run_returns_the_completed_process(sut, fake_subprocess):
    fake_subprocess.on(["gh", "--version"], stdout="gh 2.0\n")

    result = sut.run(["gh", "--version"])

    assert result.stdout == "gh 2.0\n"
    assert result.returncode == 0
    assert fake_subprocess.commands(["gh"]) == [["gh", "--version"]]


def test_bot_login_reads_the_identity_from_gh(sut, fake_subprocess):
    fake_subprocess.on([sut.gh_as_bot()], stdout=" os-autoinst-review \n")

    assert sut.bot_login() == "os-autoinst-review"


def test_bot_login_falls_back_when_gh_fails(sut, fake_subprocess):
    fake_subprocess.on([sut.gh_as_bot()], returncode=1)

    assert sut.bot_login() == sut.BOT_FALLBACK


def test_census_skips_empty_nodes(sut, mocker):
    page = {"pageInfo": {"hasNextPage": False, "endCursor": ""}, "nodes": [None, census_node()]}
    mocker.patch.object(
        sut, "run", return_value=MagicMock(returncode=0, stderr="", stdout=json.dumps({"data": {"search": page}}))
    )

    assert [facts.number for facts in sut.fetch_census(["os-autoinst"], [], "os-autoinst-review")] == [7779]


def test_pr_state_raises_when_the_head_cannot_be_read(sut, mocker):
    mocker.patch.object(sut, "run", return_value=MagicMock(returncode=1, stderr="no such PR", stdout=""))

    with pytest.raises(RuntimeError, match=r"cannot read head of os-autoinst/openQA#1: no such PR"):
        sut.pr_state(make_candidate(sut), "bot")


@pytest.mark.parametrize("line", ["too,few,columns", "a,b,c,d,not-a-number,e,f"])
def test_parse_wait_returns_none_for_unparsable_rows(sut, line):
    assert sut.parse_wait(line) is None


def test_cache_dir_honours_the_cache_flag(load_script, tmp_path):
    real = load_script("review-bot-batch")

    assert real.cache_dir(argparse.Namespace(cache=str(tmp_path / "x"))) == tmp_path / "x"
    assert real.cache_dir(argparse.Namespace(cache=None)) == real.DEFAULT_CACHE


def test_discover_checkouts_skips_roots_that_do_not_exist(sut, tmp_path):
    assert sut.discover_checkouts([tmp_path / "absent"]) == {}


def test_discover_checkouts_maps_the_origin_repository(sut, tmp_path, fake_subprocess):
    checkout = tmp_path / "root" / "openQA" / ".git"
    checkout.mkdir(parents=True)
    (checkout / "config").write_text('[remote "origin"]\n')
    fake_subprocess.on(["git"], stdout="git@github.com:os-autoinst/openQA.git\n")

    assert sut.discover_checkouts([tmp_path / "root"]) == {"os-autoinst/openQA": tmp_path / "root" / "openQA"}


def test_ensure_checkout_requires_clone_permission(sut, tmp_path):
    with pytest.raises(RuntimeError, match="no local checkout for os-autoinst/openQA"):
        sut.ensure_checkout("os-autoinst/openQA", {}, tmp_path, allow_clone=False)


def test_ensure_checkout_reports_a_failed_clone(sut, tmp_path, fake_subprocess):
    fake_subprocess.on(["git", "clone"], stderr="repository not found", returncode=128)

    with pytest.raises(RuntimeError, match="cannot clone os-autoinst/openQA: repository not found"):
        sut.ensure_checkout("os-autoinst/openQA", {}, tmp_path, allow_clone=True)


def test_confirm_posted_is_false_when_the_state_cannot_be_read(sut, mocker):
    mocker.patch.object(sut, "pause")
    mocker.patch.object(sut, "pr_state", side_effect=RuntimeError("502"))
    outcome = make_outcome(sut, ok=True)

    assert sut.confirm_posted(make_candidate(sut), "bot", outcome, dry_run=False) == (False, "502")


def test_infer_owner_reads_the_origin(sut, fake_subprocess):
    fake_subprocess.on(["git", "remote", "get-url"], stdout="git@github.com:os-autoinst/openQA.git\n")

    assert sut.infer_owner() == "os-autoinst"


def test_infer_owner_is_empty_without_a_github_origin(sut, fake_subprocess):
    fake_subprocess.on(["git", "remote", "get-url"], returncode=1)

    assert not sut.infer_owner()


def review_args(*, dry_run: bool = False) -> argparse.Namespace:
    return argparse.Namespace(
        no_clone=False,
        runner="pi",
        dry_run=dry_run,
        model="",
        auto=False,
        runner_args=[],
        timeout=60.0,
        no_post=False,
        pr=[],
    )


def test_review_candidate_reports_a_dispatch_failure(sut, tmp_path, mocker, capsys):
    mocker.patch.object(sut, "ensure_checkout", side_effect=RuntimeError("no runner"))

    ok = sut.review_candidate(
        make_candidate(sut),
        make_state(sut),
        ("C1", CUTOFF),
        args=review_args(),
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips={},
        cache=tmp_path,
    )

    assert ok is False
    assert "FAILED  os-autoinst/openQA#1: no runner" in capsys.readouterr().err


def test_review_candidate_does_not_write_the_ledger_in_a_dry_run(sut, tmp_path, mocker):
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log="/log/1"))
    mocker.patch.object(sut, "confirm_posted", return_value=(True, ""))
    record_wait = mocker.patch.object(sut, "record_wait")

    sut.review_candidate(
        make_candidate(sut),
        make_state(sut),
        ("C1", CUTOFF),
        args=review_args(dry_run=True),
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips={},
        cache=tmp_path,
    )

    record_wait.assert_not_called()


def test_review_candidate_reports_a_changed_workspace_without_confirming(sut, tmp_path, mocker, capsys):
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(
        sut,
        "run_review",
        return_value=sut.ReviewOutcome(
            ok=False, skipped=False, log=tmp_path / "1.log", reason="workspace changed: dirty planted.py"
        ),
    )
    mocker.patch.object(sut, "confirm_posted", side_effect=AssertionError("no API lookup after a changed workspace"))

    ok = sut.review_candidate(
        make_candidate(sut),
        make_state(sut),
        ("C1", CUTOFF),
        args=review_args(dry_run=True),
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips={},
        cache=tmp_path,
    )

    err = capsys.readouterr().err
    assert ok is False
    assert "FAILED  os-autoinst/openQA#1" in err
    assert "workspace changed: dirty planted.py" in err


def test_pause_sleeps(sut, mocker):
    clock = mocker.Mock()
    mocker.patch.object(sut, "time", clock)

    sut.pause(2.5)

    clock.sleep.assert_called_once_with(2.5)


def test_review_candidate_reports_why_the_confirmation_failed(sut, tmp_path, mocker, capsys):
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "pause")
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, log="/log/1"))
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, head="abc123"))

    sut.review_candidate(
        make_candidate(sut),
        make_state(sut),
        ("C1", CUTOFF),
        args=review_args(),
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips={},
        cache=tmp_path,
    )

    err = capsys.readouterr().err
    assert "FAILED  os-autoinst/openQA#1" in err
    assert "review not visible on abc123" in err


def test_runner_env_keeps_the_report_next_to_the_log(sut, monkeypatch, tmp_path):
    monkeypatch.delenv("REVIEW_BOT_REPORT", raising=False)
    report = tmp_path / "os-autoinst-openQA-1.report.md"
    assert sut.runner_env(dry_run=False, out_dir=tmp_path, report=report)["REVIEW_BOT_REPORT"] == str(report)


def test_runner_env_leaves_the_report_path_out_of_dry_runs(sut, monkeypatch, tmp_path):
    monkeypatch.setenv("REVIEW_BOT_REPORT", "/tmp/from-the-outer-shell.report.md")
    env = sut.runner_env(dry_run=True, out_dir=tmp_path, report=tmp_path / "os-autoinst-openQA-1.report.md")
    assert "REVIEW_BOT_REPORT" not in env


POLLUTED_ENVIRON = {
    "REVIEW_ASSISTANT_GH_TOKEN": "gh-write",
    "GITHUB_TOKEN": "gh-token",
    "GH_TOKEN": "gh-token-env",
    "GH_AS_BOT_MODE": "write",
    "AWS_SECRET_ACCESS_KEY": "aws",
    "GOOGLE_APPLICATION_CREDENTIALS": "/home/okurz/.config/gcloud/creds.json",
    "SSH_AUTH_SOCK": "/run/user/1000/keyring/ssh",
    "KRB5CCNAME": "FILE:/tmp/krb5cc",
    "GPG_AGENT_INFO": "/run/user/1000/gnupg/S.gpg-agent:0:1",
    "ANTHROPIC_API_KEY": "sk-ant",
    "REVIEW_BOT_REPORT": "/tmp/from-the-outer-shell.report.md",
}


@pytest.mark.parametrize("dry_run", [False, True])
def test_runner_env_holds_no_inherited_secret(sut, monkeypatch, tmp_path, dry_run):
    for name, value in POLLUTED_ENVIRON.items():
        monkeypatch.setenv(name, value)
    env = sut.runner_env(dry_run=dry_run, out_dir=tmp_path)
    assert set(POLLUTED_ENVIRON).isdisjoint(env)
    assert env["REVIEW_BOT_HANDOVER"] == str(tmp_path)


def test_runner_env_keeps_the_shell_and_model_settings(sut, monkeypatch, tmp_path):
    for name in ("PATH", "HOME", "LANG", "TERM", "PI_MODEL", "HTTPS_PROXY"):
        monkeypatch.setenv(name, f"kept-{name}")
    env = sut.runner_env(dry_run=True, out_dir=tmp_path)
    assert env["PATH"] == "kept-PATH"
    assert env["PI_MODEL"] == "kept-PI_MODEL"
    assert env["HTTPS_PROXY"] == "kept-HTTPS_PROXY"
    assert "TMPDIR" not in env


def test_run_review_points_the_report_at_the_log_dir(sut, tmp_path, mocker):
    patch_checkout(mocker, sut)
    proc = fake_session(mocker, sut)
    cand = make_candidate(sut)
    sut.run_review(cand, tmp_path, dry_run=False, log_dir=tmp_path, timeout=5)
    assert proc.call_args.kwargs["env"]["REVIEW_BOT_REPORT"] == str(tmp_path / f"{cand.slug}.report.md")


def test_checks_pending_treats_an_unapproved_ci_run_as_pending(sut):
    runs = [
        {"name": "ci", "status": "completed", "conclusion": "action_required"},
        {"name": ".github/workflows/checklist.yml", "status": "completed", "conclusion": "success"},
    ]

    assert sut.checks_pending(runs) is True


def test_checks_pending_treats_a_running_ci_run_as_pending(sut):
    assert sut.checks_pending([{"name": "ci", "status": "in_progress", "conclusion": None}]) is True


def test_checks_pending_treats_a_missing_ci_run_as_pending(sut):
    assert sut.checks_pending([{"name": "Checklist job", "status": "completed", "conclusion": "success"}]) is True


def test_checks_pending_is_false_once_ci_finished(sut):
    runs = [{"name": "ci", "status": "completed", "conclusion": "failure"}]

    assert sut.checks_pending(runs) is False


def test_head_runs_reads_the_runs_of_one_head(sut, mocker):
    payload = '{"workflow_runs": [{"name": "ci", "status": "completed", "conclusion": "success"}]}'
    run = mocker.patch.object(sut, "run", return_value=MagicMock(returncode=0, stdout=payload))

    assert sut.head_runs("o/r", "abc") == [{"name": "ci", "status": "completed", "conclusion": "success"}]
    assert "head_sha=abc" in run.call_args.args[0][-1]


def test_head_runs_treats_a_failed_read_as_no_runs(sut, mocker):
    mocker.patch.object(sut, "run", return_value=MagicMock(returncode=1, stdout=""))

    assert sut.head_runs("o/r", "abc") == []


def test_review_candidate_defers_a_skip_while_ci_waits_for_approval(sut, mocker, tmp_path):
    cand = make_candidate(sut, number=744, repo="openSUSE/qem-bot")
    skips: dict[str, str] = {}
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, skipped=True))
    mocker.patch.object(
        sut, "head_runs", return_value=[{"name": "ci", "status": "completed", "conclusion": "action_required"}]
    )
    mocker.patch.object(sut, "confirm_posted", return_value=(True, ""))
    args = argparse.Namespace(
        runner="pi",
        dry_run=True,
        model="",
        auto=False,
        runner_args=[],
        timeout=1,
        no_post=True,
        no_clone=False,
        roots=[],
        log_dir="",
    )

    ok = sut.review_candidate(
        cand,
        make_state(sut, head="3f987d4"),
        ("C3", "2026-01-01T00:00:00Z"),
        args=args,
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips=skips,
        cache=tmp_path,
    )

    assert ok is True
    assert skips == {}
    assert not (tmp_path / sut.SKIP_LEDGER).exists()


def test_review_candidate_records_a_skip_once_ci_finished(sut, mocker, tmp_path):
    cand = make_candidate(sut, number=744, repo="openSUSE/qem-bot")
    skips: dict[str, str] = {}
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, skipped=True))
    mocker.patch.object(sut, "head_runs", return_value=[{"name": "ci", "status": "completed", "conclusion": "success"}])
    mocker.patch.object(sut, "confirm_posted", return_value=(True, ""))
    args = argparse.Namespace(
        runner="pi",
        dry_run=True,
        model="",
        auto=False,
        runner_args=[],
        timeout=1,
        no_post=True,
        no_clone=False,
        roots=[],
        log_dir="",
    )

    sut.review_candidate(
        cand,
        make_state(sut, head="9bf1372"),
        ("C3", "2026-01-01T00:00:00Z"),
        args=args,
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips=skips,
        cache=tmp_path,
    )

    head, stamp = sut.skip_record(skips["openSUSE/qem-bot#744"])
    assert (head, len(stamp)) == ("9bf1372", len("2026-12-04T20:00:00Z"))


def test_deferral_active_holds_the_same_head_inside_the_cooldown(sut):
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    row = {"head": "abc", "at": "2026-11-30T11:45:00Z"}

    assert sut.deferral_active(row, "abc", now=now, cooldown=1800) is True


def test_deferral_active_releases_the_head_once_the_cooldown_has_passed(sut):
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    row = {"head": "abc", "at": "2026-11-30T11:29:00Z"}

    assert sut.deferral_active(row, "abc", now=now, cooldown=1800) is False


def test_deferral_active_releases_a_new_head_at_once(sut):
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
    row = {"head": "abc", "at": "2026-11-30T11:59:00Z"}

    assert sut.deferral_active(row, "def", now=now, cooldown=1800) is False


def test_deferral_active_is_false_without_a_record(sut):
    assert sut.deferral_active(None, "abc", now=datetime.now(UTC), cooldown=1800) is False


def test_deferral_ledger_round_trip_and_malformed_cache(sut, tmp_path):
    path = tmp_path / "deferred.json"
    deferrals = {"o/r#7": {"head": "abc", "at": "2026-11-30T11:00:00Z", "count": 1}}
    sut.save_deferrals(path, deferrals)

    assert sut.load_deferrals(path) == deferrals

    path.write_text('{"o/r#7": {"head": "abc", "at": "2026-11-30T11:00:00Z"}}', encoding="utf-8")
    assert sut.load_deferrals(path)["o/r#7"]["count"] == 1

    path.write_text('{"o/r#7": "not a row", "o/r#8": {"head": 1}}', encoding="utf-8")
    assert sut.load_deferrals(path) == {}

    path.write_text("[1, 2]", encoding="utf-8")
    assert sut.load_deferrals(path) == {}

    path.write_text("not json", encoding="utf-8")
    assert sut.load_deferrals(path) == {}


def test_record_deferral_counts_repeats_of_one_head(sut, tmp_path, mocker):
    mocker.patch.object(sut, "stamp_now", return_value="2026-11-30T11:00:00Z")
    path = tmp_path / "deferred.json"
    deferrals: dict[str, dict[str, Any]] = {}
    candidate = make_candidate(sut, number=744, repo="o/r")

    sut.record_deferral(path, candidate, make_state(sut, head="abc"), deferrals)
    sut.record_deferral(path, candidate, make_state(sut, head="abc"), deferrals)
    assert deferrals["o/r#744"]["count"] == 2

    sut.record_deferral(path, candidate, make_state(sut, head="def"), deferrals)
    assert deferrals["o/r#744"] == {"head": "def", "at": "2026-11-30T11:00:00Z", "count": 1}


def test_ledger_rows_without_an_outcome_count_as_attempts_only(sut, tmp_path):
    path = tmp_path / sut.WAITS_FILE
    write_ledger(sut, tmp_path, [ledger_row(sut, number=1, outcome="defer")])
    assert sut.review_counts(path) == ({}, 0, 1)


def test_main_stops_at_the_attempt_ceiling(sut, tmp_path, mocker, cache, capsys):
    write_ledger(sut, cache, [ledger_row(sut, number=n, outcome="defer") for n in range(sut.QUOTA_ATTEMPTS_GLOBAL)])
    run_review = review_one(sut, mocker, tmp_path, make_facts(sut, number=1))
    err = capsys.readouterr().err
    assert run_review.call_count == 0
    assert f"stop  attempt ceiling {sut.QUOTA_ATTEMPTS_GLOBAL} sessions in 24h reached" in err


def test_a_head_is_parked_after_repeated_deferrals(sut, tmp_path, mocker, cache, capsys):
    facts = make_facts(sut, number=1)
    write_ledger(sut, cache, [])
    sut.save_deferrals(
        cache / sut.DEFER_LEDGER,
        {"os-autoinst/openQA#1": {"head": facts.state.head, "at": sut.stamp_hours_ago(2), "count": 2}},
    )
    patch_cycle(sut, mocker, [facts], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "pause")
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, head=facts.state.head))
    mocker.patch.object(sut, "checks_pending", return_value=True)
    run_review = mocker.patch.object(
        sut, "run_review", return_value=make_outcome(sut, ok=True, skipped=True, log="/log/1")
    )
    sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs")])
    err = capsys.readouterr().err
    assert run_review.call_count == 1
    assert "skip  os-autoinst/openQA#1" in err
    assert "parked after 3 deferrals" in err
    assert sut.load_skips(cache / sut.SKIP_LEDGER)


def test_a_deferral_from_an_old_head_does_not_park_a_new_head(sut, tmp_path, mocker, cache, capsys):
    facts = make_facts(sut, number=1, head="new_head")
    write_ledger(sut, cache, [])
    sut.save_deferrals(
        cache / sut.DEFER_LEDGER,
        {"os-autoinst/openQA#1": {"head": "old_head", "at": sut.stamp_hours_ago(2), "count": 2}},
    )
    patch_cycle(sut, mocker, [facts], checkouts={"os-autoinst/openQA": tmp_path})
    mocker.patch.object(sut, "pause")
    mocker.patch.object(sut, "pr_state", return_value=make_state(sut, head="new_head"))
    mocker.patch.object(sut, "checks_pending", return_value=True)
    run_review = mocker.patch.object(
        sut, "run_review", return_value=make_outcome(sut, ok=True, skipped=True, log="/log/1")
    )
    sut.main(["--owner", "os-autoinst", "--limit", "1", "--log-dir", str(tmp_path / "logs")])
    err = capsys.readouterr().err
    assert run_review.call_count == 1
    assert "defer  os-autoinst/openQA#1" in err
    assert "parked after 3 deferrals" not in err
    assert not sut.load_skips(cache / sut.SKIP_LEDGER)
    assert sut.load_deferrals(cache / sut.DEFER_LEDGER)["os-autoinst/openQA#1"]["head"] == "new_head"


def test_record_deferral_keys_the_head_and_stamps_it(sut, tmp_path, mocker):
    mocker.patch.object(sut, "stamp_now", return_value="2026-11-30T11:00:00Z")
    path = tmp_path / "deferred.json"
    deferrals: dict[str, dict[str, str]] = {}

    sut.record_deferral(path, make_candidate(sut, number=744, repo="o/r"), make_state(sut, head="abc"), deferrals)

    assert deferrals == {"o/r#744": {"head": "abc", "at": "2026-11-30T11:00:00Z", "count": 1}}
    assert sut.load_deferrals(path) == deferrals


def test_owed_work_holds_a_deferred_head_during_its_cooldown(sut):
    facts = make_facts(sut, head="abc", repo="o/r", number=3)
    deferrals = {"o/r#3": {"head": "abc", "at": "2026-11-30T11:50:00Z"}}
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    candidates, owed = sut.owed_work([facts], "bot", skips={}, cutoff="2026-01-01", deferrals=deferrals, now=now)

    assert candidates == []
    assert owed == {}


def test_owed_work_reviews_a_deferred_head_after_the_cooldown(sut):
    facts = make_facts(sut, head="abc", repo="o/r", number=3)
    deferrals = {"o/r#3": {"head": "abc", "at": "2026-11-30T10:00:00Z"}}
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    candidates, _owed = sut.owed_work([facts], "bot", skips={}, cutoff="2026-01-01", deferrals=deferrals, now=now)

    assert [cand.number for cand in candidates] == [3]


def test_owed_work_recheck_ignores_a_deferral(sut):
    facts = make_facts(sut, head="abc", repo="o/r", number=3)
    deferrals = {"o/r#3": {"head": "abc", "at": "2026-11-30T11:59:00Z"}}
    now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)

    candidates, _owed = sut.owed_work(
        [facts], "bot", skips={}, cutoff="2026-01-01", recheck=True, deferrals=deferrals, now=now
    )

    assert [cand.number for cand in candidates] == [3]


def test_review_candidate_records_a_deferral_while_ci_waits(sut, mocker, tmp_path):
    cand = make_candidate(sut, number=744, repo="openSUSE/qem-bot")
    deferrals: dict[str, dict[str, str]] = {}
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True, skipped=True))
    mocker.patch.object(
        sut, "head_runs", return_value=[{"name": "ci", "status": "completed", "conclusion": "action_required"}]
    )
    mocker.patch.object(sut, "confirm_posted", return_value=(True, ""))
    args = argparse.Namespace(
        runner="pi",
        dry_run=False,
        model="",
        auto=False,
        runner_args=[],
        timeout=1,
        no_post=True,
        no_clone=False,
        roots=[],
        log_dir="",
    )

    sut.review_candidate(
        cand,
        make_state(sut, head="3f987d4"),
        ("C3", "2026-01-01T00:00:00Z"),
        args=args,
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips={},
        cache=tmp_path,
        deferrals=deferrals,
    )

    assert deferrals["openSUSE/qem-bot#744"]["head"] == "3f987d4"
    assert sut.load_deferrals(tmp_path / sut.DEFER_LEDGER) == deferrals


@pytest.mark.parametrize(
    ("association", "verdict", "repo", "expected"),
    [
        ("FIRST_TIME_CONTRIBUTOR", "APPROVE", "openSUSE/qem-bot", True),
        ("CONTRIBUTOR", "APPROVE", "openSUSE/qem-bot", True),
        ("NONE", "APPROVE", "openSUSE/qem-bot", False),
        ("MEMBER", "APPROVE", "openSUSE/qem-bot", False),
        ("FIRST_TIME_CONTRIBUTOR", "REQUEST_CHANGES", "openSUSE/qem-bot", False),
        ("FIRST_TIME_CONTRIBUTOR", "COMMENT", "openSUSE/qem-bot", False),
        ("FIRST_TIME_CONTRIBUTOR", "APPROVE", "os-autoinst/openQA", False),
    ],
)
def test_may_approve_run_needs_all_four_conditions(sut, association, verdict, repo, expected):
    facts = make_facts(sut, repo=repo, number=744)
    facts = sut.PrFacts(**{**facts.__dict__, "author_association": association})

    assert sut.may_approve_run(facts, verdict=verdict, repos=frozenset({"openSUSE/qem-bot"})) is expected


def test_facts_from_node_reads_the_author_association(sut):
    node = {
        "number": 744,
        "repository": {"nameWithOwner": "openSUSE/qem-bot"},
        "author": {"login": "newcomer"},
        "authorAssociation": "FIRST_TIME_CONTRIBUTOR",
        "headRefOid": "abc",
        "commits": {"nodes": []},
        "reviews": {"nodes": []},
    }

    assert sut.facts_from_node(node, "bot").author_association == "FIRST_TIME_CONTRIBUTOR"


def test_held_run_ids_lists_only_runs_waiting_for_approval(sut, mocker):
    runs = [
        {"id": 11, "name": "ci", "status": "completed", "conclusion": "action_required"},
        {"id": 12, "name": "ci", "status": "completed", "conclusion": "success"},
        {"id": 13, "name": "checklist", "status": "completed", "conclusion": "success"},
    ]
    mocker.patch.object(sut, "head_runs", return_value=runs)

    assert sut.held_run_ids("openSUSE/qem-bot", "abc") == [11]


def test_approve_held_runs_calls_the_approve_endpoint_for_each_held_run(sut, mocker):
    facts = sut.PrFacts(**{
        **make_facts(sut, repo="openSUSE/qem-bot", number=744).__dict__,
        "author_association": "FIRST_TIME_CONTRIBUTOR",
        "head": "abc",
    })
    mocker.patch.object(sut, "held_run_ids", return_value=[11, 12])
    run = mocker.patch.object(sut, "run", return_value=MagicMock(returncode=0, stderr=""))

    released = sut.approve_held_runs(facts, verdict="APPROVE", dry_run=False)

    assert released == [11, 12]
    calls = [call.args[0] for call in run.call_args_list]
    assert calls == [
        [sut.gh_as_bot(), "api", "repos/openSUSE/qem-bot/actions/runs/11/approve", "-X", "POST"],
        [sut.gh_as_bot(), "api", "repos/openSUSE/qem-bot/actions/runs/12/approve", "-X", "POST"],
    ]


def test_approve_held_runs_does_nothing_in_a_dry_run(sut, mocker):
    facts = sut.PrFacts(**{
        **make_facts(sut, repo="openSUSE/qem-bot", number=744).__dict__,
        "author_association": "FIRST_TIME_CONTRIBUTOR",
    })
    run = mocker.patch.object(sut, "run")

    assert sut.approve_held_runs(facts, verdict="APPROVE", dry_run=True) == []
    run.assert_not_called()


def test_approve_held_runs_does_nothing_for_an_unqualified_pr(sut, mocker):
    facts = sut.PrFacts(**{
        **make_facts(sut, repo="openSUSE/qem-bot", number=744).__dict__,
        "author_association": "MEMBER",
    })
    run = mocker.patch.object(sut, "run")

    assert sut.approve_held_runs(facts, verdict="APPROVE", dry_run=False) == []
    run.assert_not_called()


def test_approve_held_runs_reports_a_refused_approval_and_keeps_going(sut, mocker, capsys):
    facts = sut.PrFacts(**{
        **make_facts(sut, repo="openSUSE/qem-bot", number=744).__dict__,
        "author_association": "CONTRIBUTOR",
        "head": "abc",
    })
    mocker.patch.object(sut, "held_run_ids", return_value=[11, 12])
    run = mocker.patch.object(
        sut, "run", side_effect=[MagicMock(returncode=1, stderr="403"), MagicMock(returncode=0, stderr="")]
    )

    assert sut.approve_held_runs(facts, verdict="APPROVE", dry_run=False) == [12]
    assert "run=11 failed: 403" in capsys.readouterr().err
    assert run.call_count == 2


def test_approve_after_post_releases_nothing_when_the_handover_is_unreadable(sut, mocker, tmp_path):
    facts = sut.PrFacts(**{
        **make_facts(sut, repo="openSUSE/qem-bot", number=744).__dict__,
        "author_association": "FIRST_TIME_CONTRIBUTOR",
    })
    mocker.patch.object(sut, "read_handover", side_effect=RuntimeError("no handover"))
    approve = mocker.patch.object(sut, "approve_held_runs")

    assert (
        sut.approve_after_post(make_candidate(sut, repo="openSUSE/qem-bot", number=744), facts, tmp_path, dry_run=False)
        == []
    )
    approve.assert_not_called()


def test_workflow_write_verbs_reach_only_the_approve_endpoint(sut):
    """Every workflow write endpoint the batch can build is the approve call; a re-run or a dispatch is never built."""
    source = pathlib.Path(sut.__file__).read_text(encoding="utf-8")
    for forbidden in ("/rerun", "/rerun-failed-jobs", "/cancel", "/dispatches", "/enable", "/disable"):
        assert forbidden not in source, forbidden
    assert source.count("/actions/runs/{run_id}/approve") == 1


def test_review_candidate_reports_an_approved_run_after_a_confirmed_post(sut, mocker, tmp_path, capsys):
    cand = make_candidate(sut, number=744, repo="openSUSE/qem-bot")
    facts = sut.PrFacts(**{
        **make_facts(sut, repo="openSUSE/qem-bot", number=744).__dict__,
        "author_association": "FIRST_TIME_CONTRIBUTOR",
    })
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True))
    mocker.patch.object(sut, "post_from_host", return_value=True)
    mocker.patch.object(sut, "post_and_confirm", return_value=(True, ""))
    mocker.patch.object(sut, "approve_after_post", return_value=[11])
    args = argparse.Namespace(
        runner="pi",
        dry_run=False,
        model="",
        auto=False,
        runner_args=[],
        timeout=1,
        no_post=False,
        no_clone=False,
        roots=[],
        log_dir="",
        handover=True,
    )

    assert (
        sut.review_candidate(
            cand,
            make_state(sut, head="abc"),
            ("C3", "2026-01-01T00:00:00Z"),
            args=args,
            checkouts={},
            log_dir=tmp_path,
            login="bot",
            skips={},
            cache=tmp_path,
            facts=facts,
        )
        is True
    )
    assert "approved  openSUSE/qem-bot#744  runs=11" in capsys.readouterr().err


def test_approve_after_post_releases_nothing_when_the_handover_is_unreadable_on_disk(sut, tmp_path):
    facts = sut.PrFacts(**{
        **make_facts(sut, repo="openSUSE/qem-bot", number=744).__dict__,
        "author_association": "FIRST_TIME_CONTRIBUTOR",
    })

    assert (
        sut.approve_after_post(make_candidate(sut, repo="openSUSE/qem-bot", number=744), facts, tmp_path, dry_run=False)
        == []
    )


def test_review_candidate_stays_quiet_when_a_post_releases_no_run(sut, mocker, tmp_path, capsys):
    cand = make_candidate(sut, number=744, repo="openSUSE/qem-bot")
    facts = sut.PrFacts(**{
        **make_facts(sut, repo="openSUSE/qem-bot", number=744).__dict__,
        "author_association": "MEMBER",
    })
    mocker.patch.object(sut, "ensure_checkout", return_value=tmp_path)
    mocker.patch.object(sut, "run_review", return_value=make_outcome(sut, ok=True))
    mocker.patch.object(sut, "post_from_host", return_value=True)
    mocker.patch.object(sut, "post_and_confirm", return_value=(True, ""))
    mocker.patch.object(sut, "approve_after_post", return_value=[])
    args = argparse.Namespace(
        runner="pi",
        dry_run=False,
        model="",
        auto=False,
        runner_args=[],
        timeout=1,
        no_post=False,
        no_clone=False,
        roots=[],
        log_dir="",
        handover=True,
    )

    sut.review_candidate(
        cand,
        make_state(sut, head="abc"),
        ("C3", "2026-01-01T00:00:00Z"),
        args=args,
        checkouts={},
        log_dir=tmp_path,
        login="bot",
        skips={},
        cache=tmp_path,
        facts=facts,
    )

    assert "approved" not in capsys.readouterr().err


def test_approve_after_post_reads_the_verdict_and_releases_the_runs(sut, mocker, tmp_path):
    cand = make_candidate(sut, number=744, repo="openSUSE/qem-bot")
    facts = sut.PrFacts(**{
        **make_facts(sut, repo="openSUSE/qem-bot", number=744).__dict__,
        "author_association": "FIRST_TIME_CONTRIBUTOR",
    })
    mocker.patch.object(sut, "read_handover", return_value=MagicMock(event="APPROVE"))
    approve = mocker.patch.object(sut, "approve_held_runs", return_value=[11])

    assert sut.approve_after_post(cand, facts, tmp_path, dry_run=False) == [11]
    approve.assert_called_once_with(facts, verdict="APPROVE", dry_run=False)
