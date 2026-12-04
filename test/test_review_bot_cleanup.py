"""Tests for review-bot-cleanup: planning the three actions and applying them as the bot."""

import json
from pathlib import Path

import pytest

LOGIN = "os-autoinst-review"


@pytest.fixture
def sut(load_script):
    return load_script("review-bot-cleanup")


@pytest.fixture
def bot_cmd(gh_as_bot_stub) -> str:
    """Return the shim path the fake subprocess answers under."""
    return str(gh_as_bot_stub)


@pytest.fixture(autouse=True)
def gh_as_bot_stub(tmp_path, monkeypatch):
    """Point the shim at a fixed path, so no test reads a host token."""
    stub = tmp_path / "gh-as-bot"
    stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("REVIEW_BOT_GH_AS_BOT", str(stub))
    return stub


def review(
    sut,
    node="r1",
    *,
    database_id=1,
    state="COMMENTED",
    body="A verdict.",
    commit="h1",
    submitted="2026-11-01T00:00:00Z",
    url=None,
):
    return sut.Review(
        node_id=node,
        database_id=database_id,
        state=state,
        body=body,
        commit=commit,
        submitted_at=submitted,
        url=url or f"https://github.com/o/r/pull/1#pullrequestreview-{database_id}",
    )


def comment(
    sut,
    node="c1",
    *,
    database_id=1,
    body="A finding.",
    path="lib/x.pm",
    line=10,
    minimized=False,
    created="2026-11-01T00:00:00Z",
    thread="t1",
    reply=False,
):
    return sut.Comment(
        node_id=node,
        database_id=database_id,
        body=body,
        path=path,
        line=line,
        minimized=minimized,
        created_at=created,
        thread=thread,
        reply=reply,
    )


def pull(sut, *, reviews=(), comments=(), issue_comments=(), head="h1", number=1, repo="os-autoinst/openQA"):
    return sut.Pull(
        repo=repo,
        number=number,
        head=head,
        reviews=reviews,
        comments=comments,
        issue_comments=issue_comments,
    )


def search_payload(*nodes: object, has_next: bool = False, cursor: str = "c1"):
    return {"search": {"pageInfo": {"hasNextPage": has_next, "endCursor": cursor}, "nodes": list(nodes)}}


def search_node(*, number=1, repo="os-autoinst/openQA", head="h1", reviews=()):
    return {
        "number": number,
        "headRefOid": head,
        "repository": {"nameWithOwner": repo},
        "reviews": {"nodes": list(reviews)},
    }


def graphql_review(login=LOGIN, state="CHANGES_REQUESTED", commit="h1", node="r1", database_id=11):
    return {
        "id": node,
        "databaseId": database_id,
        "state": state,
        "body": "A verdict.",
        "submittedAt": "2026-11-01T00:00:00Z",
        "url": f"https://github.com/o/r/pull/1#pullrequestreview-{database_id}",
        "commit": {"oid": commit},
        "author": {"login": login},
    }


def graphql_comment(
    login=LOGIN,
    node="c1",
    *,
    reply_to=None,
    minimized=False,
    path="lib/x.pm",
    line=10,
    body="A finding.",
    created="2026-11-01T00:00:00Z",
):
    return {
        "id": node,
        "databaseId": 7,
        "body": body,
        "path": path,
        "line": line,
        "isMinimized": minimized,
        "createdAt": created,
        "replyTo": {"id": reply_to} if reply_to else None,
        "author": {"login": login},
    }


def pull_payload(*, threads=(), issue_comments=()):
    pull_request = {"reviewThreads": {"nodes": list(threads)}, "comments": {"nodes": list(issue_comments)}}
    return {"repository": {"pullRequest": pull_request}}


def thread(*comments: object, node: str = "t1"):
    return {"id": node, "comments": {"nodes": list(comments)}}


def test_gh_as_bot_prefers_the_env_override(sut, monkeypatch):
    monkeypatch.setenv("REVIEW_BOT_GH_AS_BOT", "/opt/gh-as-bot")

    assert sut.gh_as_bot() == "/opt/gh-as-bot"


def test_gh_as_bot_falls_back_to_the_shim_beside_the_script(sut, monkeypatch):
    monkeypatch.delenv("REVIEW_BOT_GH_AS_BOT", raising=False)

    assert sut.gh_as_bot() == str(Path(sut.__file__).resolve().parent / "gh-as-bot")


def test_run_returns_the_completed_process(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd, "api", "user"], stdout="ok\n")

    assert sut.run([bot_cmd, "api", "user"]).stdout == "ok\n"


def test_graphql_answers_the_data_mapping(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd], stdout=json.dumps({"data": {"search": "yes"}}))

    assert sut.graphql("query", q="scope") == {"search": "yes"}


def test_graphql_passes_numbers_typed(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd], stdout=json.dumps({"data": {}}))
    sut.graphql("query", number=7, name="openQA")

    assert fake_subprocess.commands([bot_cmd])[0][4:] == ["query=query", "-F", "number=7", "-f", "name=openQA"]


def test_graphql_reports_a_failing_call(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd], stderr="boom", returncode=1)

    with pytest.raises(sut.CleanupError, match="graphql call failed: boom"):
        sut.graphql("query")


def test_graphql_reports_a_refused_query(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd], stdout=json.dumps({"errors": [{"message": "no such pull"}]}))

    with pytest.raises(sut.CleanupError, match="graphql refused the call: no such pull"):
        sut.graphql("query")


def test_bot_login_returns_the_login(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd, "api", "user"], stdout=f"{LOGIN}\n")

    assert sut.bot_login() == LOGIN


def test_bot_login_falls_back_to_the_known_identity(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd, "api", "user"], stdout="", returncode=1)

    assert sut.bot_login() == "os-autoinst-review"


def test_search_scopes_cover_owners_and_repos(sut):
    assert sut.search_scopes(["os-autoinst"], ["openSUSE/mtui"]) == [
        "user:os-autoinst is:pr is:open archived:false",
        "repo:openSUSE/mtui is:pr is:open archived:false",
    ]


def test_pull_from_node_keeps_only_the_bots_reviews(sut):
    node = search_node(reviews=[graphql_review(), graphql_review(login="perlpunk", node="r2", database_id=12)])

    got = sut.pull_from_node(node, LOGIN)

    assert [(item.node_id, item.state, item.commit) for item in got.reviews] == [("r1", "CHANGES_REQUESTED", "h1")]
    assert (got.repo, got.number, got.head) == ("os-autoinst/openQA", 1, "h1")


def test_pull_from_node_survives_missing_optional_fields(sut):
    node = {
        "number": 2,
        "repository": {"nameWithOwner": "openSUSE/mtui"},
        "reviews": {"nodes": [{"id": "r1", "author": {"login": LOGIN}}]},
    }

    got = sut.pull_from_node(node, LOGIN)

    assert got.reviews[0].database_id == 0
    assert (got.reviews[0].state, got.reviews[0].body, got.reviews[0].commit, got.reviews[0].url) == ("", "", "", "")


def test_list_pulls_follows_the_cursor_and_drops_unreviewed_pulls(sut, mocker):
    pages = [
        search_payload(search_node(reviews=[graphql_review()]), has_next=True),
        search_payload(search_node(number=2, reviews=[]), has_next=False),
    ]
    graphql = mocker.patch.object(sut, "graphql", side_effect=pages)

    got = sut.list_pulls(["os-autoinst"], [], LOGIN)

    assert [item.number for item in got] == [1]
    assert graphql.call_args_list[1].kwargs["cursor"] == "c1"


def test_list_pulls_deduplicates_a_pull_seen_by_two_scopes(sut, mocker):
    node = search_node(reviews=[graphql_review()])
    mocker.patch.object(sut, "graphql", return_value=search_payload(node))

    got = sut.list_pulls(["os-autoinst"], ["os-autoinst/openQA"], LOGIN)

    assert [item.number for item in got] == [1]


def test_with_comments_reads_threads_replies_and_issue_comments(sut, mocker):
    mocker.patch.object(
        sut,
        "graphql",
        return_value=pull_payload(
            threads=[
                thread(
                    graphql_comment(node="c1"),
                    graphql_comment(node="c0", login="perlpunk"),
                    graphql_comment(node="c2", reply_to="c9"),
                )
            ],
            issue_comments=[graphql_comment(node="i1", path="", line=None), graphql_comment(node="i2", login="okurz")],
        ),
    )

    got = sut.with_comments(pull(sut), LOGIN)

    assert [(item.node_id, item.path, item.reply) for item in got.comments] == [
        ("c1", "lib/x.pm", False),
        ("c2", "lib/x.pm", True),
    ]
    assert [item.node_id for item in got.issue_comments] == ["i1"]


def test_with_comments_tolerates_an_empty_pull(sut, mocker):
    mocker.patch.object(sut, "graphql", return_value={"repository": {"pullRequest": {}}})

    got = sut.with_comments(pull(sut), LOGIN)

    assert (got.comments, got.issue_comments, got.reviews) == ((), (), ())


def test_plan_supersede_keeps_the_newest_body_per_head(sut):
    reviews = [
        review(sut, "r1", body="old", submitted="2026-11-01T00:00:00Z"),
        review(sut, "r2", body="new", submitted="2026-11-02T00:00:00Z"),
        review(sut, "r3", body="", submitted="2026-11-03T00:00:00Z"),
    ]

    actions = sut.plan_supersede(pull(sut, reviews=reviews))

    assert [action.target for action in actions] == ["r1"]
    assert (
        actions[0].body == "Superseded by https://github.com/o/r/pull/1#pullrequestreview-1; same head, no code change."
    )
    assert actions[0].reason == "head h1 keeps https://github.com/o/r/pull/1#pullrequestreview-1"


def test_plan_supersede_ignores_heads_with_one_body_and_rewritten_bodies(sut):
    reviews = [
        review(
            sut,
            "r1",
            body="Superseded by https://example/1; same head, no code change.",
            submitted="2026-11-01T00:00:00Z",
        ),
        review(sut, "r2", body="new", submitted="2026-11-02T00:00:00Z"),
    ]

    assert sut.plan_supersede(pull(sut, reviews=reviews)) == []


def test_plan_dismiss_lifts_a_block_that_judges_an_old_commit(sut):
    reviews = [
        review(sut, "r1", database_id=11, state="CHANGES_REQUESTED", commit="old"),
        review(sut, "r2", database_id=12, state="COMMENTED", commit="h1", submitted="2026-11-02T00:00:00Z"),
    ]

    actions = sut.plan_dismiss(pull(sut, reviews=reviews))

    assert [(action.target, action.reason) for action in actions] == [("r1", "block on old, head h1 reviewed")]
    assert (
        actions[0].body
        == "Lifted as superseded: this review judges old, the head h1 carries https://github.com/o/r/pull/1#pullrequestreview-12."
    )


def test_plan_dismiss_waits_for_a_review_on_the_head(sut):
    reviews = [review(sut, "r1", state="CHANGES_REQUESTED", commit="old")]

    assert sut.plan_dismiss(pull(sut, reviews=reviews)) == []


def test_plan_dismiss_waits_for_a_verdict_not_a_thread_reply_on_the_head(sut):
    reviews = [
        review(sut, "r1", state="CHANGES_REQUESTED", commit="old"),
        review(sut, "r2", state="COMMENTED", commit="h1", body="", submitted="2026-11-02T00:00:00Z"),
    ]

    assert sut.plan_dismiss(pull(sut, reviews=reviews)) == []


def test_plan_dismiss_keeps_a_block_that_judges_the_head(sut):
    reviews = [
        review(sut, "r1", state="CHANGES_REQUESTED", commit="h1"),
        review(sut, "r2", state="COMMENTED", commit="h1"),
    ]

    assert sut.plan_dismiss(pull(sut, reviews=reviews)) == []


def test_plan_delete_removes_older_replies_in_one_thread(sut):
    comments = [
        comment(sut, "c1", reply=True, created="2026-11-01T00:00:00Z", body="still reproduces"),
        comment(sut, "c2", reply=True, created="2026-11-02T00:00:00Z", body="addressed"),
        comment(sut, "c3", reply=True, created="2026-11-03T00:00:00Z", body="addressed"),
    ]

    actions = sut.plan_delete(pull(sut, comments=comments))

    assert [(action.target, action.reason) for action in actions] == [
        ("c1", "older reply in the same thread"),
        ("c2", "older reply in the same thread"),
    ]


def test_plan_delete_removes_a_repeated_finding_on_the_same_line(sut):
    comments = [
        comment(sut, "c1", body="Same finding.", created="2026-11-01T00:00:00Z"),
        comment(sut, "c2", body="Same  finding.", created="2026-11-02T00:00:00Z"),
    ]

    actions = sut.plan_delete(pull(sut, comments=comments))

    assert [(action.target, action.reason) for action in actions] == [("c1", "repeats a newer bot comment")]


def test_plan_delete_keeps_distinct_findings_on_one_line(sut):
    comments = [
        comment(sut, "c1", body="First finding.", created="2026-11-01T00:00:00Z"),
        comment(sut, "c2", body="Second finding.", created="2026-11-02T00:00:00Z"),
    ]

    assert sut.plan_delete(pull(sut, comments=comments)) == []


def test_plan_delete_skips_comments_already_hidden(sut):
    comments = [
        comment(sut, "c1", reply=True, minimized=True, created="2026-11-01T00:00:00Z"),
        comment(sut, "c2", reply=True, created="2026-11-02T00:00:00Z"),
    ]

    assert sut.plan_delete(pull(sut, comments=comments)) == []


def test_plan_delete_removes_repeated_pull_request_comments(sut):
    comments = [
        comment(sut, "i1", path="", line=None, body="Summary.\nDetails.", created="2026-11-01T00:00:00Z"),
        comment(sut, "i2", path="", line=None, body="Summary. Details.", created="2026-11-02T00:00:00Z"),
    ]

    actions = sut.plan_delete(pull(sut, issue_comments=comments))

    assert [(action.target, action.reason) for action in actions] == [("i1", "repeats a newer bot comment")]


def test_plan_delete_keeps_a_single_pull_request_comment(sut):
    comments = [comment(sut, "i1", path="", line=None)]

    assert sut.plan_delete(pull(sut, issue_comments=comments)) == []


def test_plan_orders_supersede_and_dismiss_before_the_comment_noise(sut):
    reviews = [
        review(sut, "r1", state="CHANGES_REQUESTED", commit="old", submitted="2026-11-01T00:00:00Z"),
        review(sut, "r2", state="COMMENTED", commit="h1", submitted="2026-11-02T00:00:00Z"),
    ]
    comments = [
        comment(sut, "c1", reply=True, created="2026-11-01T00:00:00Z"),
        comment(sut, "c2", reply=True, created="2026-11-02T00:00:00Z"),
    ]

    actions = sut.plan([pull(sut, reviews=reviews, comments=comments)])

    assert [action.kind for action in actions] == ["dismiss", "delete"]


def test_action_line_names_kind_target_and_reason(sut):
    action = sut.Action("dismiss", "o/r", 7, "r1", "block on old")

    assert action.line() == "dismiss o/r#7 r1 (block on old)"
    assert action.slug == "dismiss o/r#7 r1"


def test_touched_bodies_keeps_the_changed_bodies(sut):
    target = pull(
        sut, reviews=[review(sut, "r1", body="old")], comments=[comment(sut, "c1")], issue_comments=[comment(sut, "i1")]
    )
    actions = [sut.Action("supersede", "o/r", 1, "r1", "reason"), sut.Action("delete", "o/r", 1, "i1", "reason")]

    assert sut.touched_bodies([target], actions) == {"r1": "old", "i1": "A finding."}


def test_write_backup_records_the_bodies_before_the_writes(sut, tmp_path):
    target = pull(sut, reviews=[review(sut, "r1", body="old")])
    actions = [sut.Action("supersede", "o/r", 1, "r1", "reason", "new")]

    path = sut.write_backup(tmp_path, [target], actions, "20261204T120000Z")

    payload = json.loads(path.read_text())
    assert path == tmp_path / "20261204T120000Z" / "backup.json"
    assert payload["bodies"] == {"r1": "old"}
    assert payload["actions"][0]["target"] == "r1"


def test_apply_action_supersedes_a_review(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd], stdout=json.dumps({"data": {}}))
    sut.apply_action(sut.Action("supersede", "o/r", 1, "r1", "reason", "new body"))

    command = fake_subprocess.commands([bot_cmd])[0]
    assert command[:4] == [bot_cmd, "api", "graphql", "-f"]
    assert "updatePullRequestReview" in command[4]
    assert command[5:] == ["-f", "review=r1", "-f", "body=new body"]


def test_apply_action_deletes_a_review_comment(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd, "api", "-X", "DELETE"], stdout="")

    sut.apply_action(sut.Action("delete", "o/r", 1, "c1", "reason", api="pulls/comments/7"))

    assert fake_subprocess.commands([bot_cmd])[0][2:] == ["-X", "DELETE", "repos/o/r/pulls/comments/7"]


def test_apply_action_reports_a_failing_delete(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd, "api", "-X", "DELETE"], stderr="nope", returncode=1)

    with pytest.raises(sut.CleanupError, match="delete failed: nope"):
        sut.apply_action(sut.Action("delete", "o/r", 1, "c1", "reason", api="pulls/comments/7"))


def test_apply_action_dismisses_a_review(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd], stdout=json.dumps({"data": {}}))
    sut.apply_action(sut.Action("dismiss", "o/r", 1, "r1", "reason", "message"))

    command = fake_subprocess.commands([bot_cmd])[0]
    assert "dismissPullRequestReview" in command[4]
    assert command[5:] == ["-f", "review=r1", "-f", "message=message"]


def test_apply_action_reports_a_refused_dismissal(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd], stdout=json.dumps({"errors": [{"message": "not dismissible"}]}))

    with pytest.raises(sut.CleanupError, match="graphql refused the call: not dismissible"):
        sut.apply_action(sut.Action("dismiss", "o/r", 1, "r1", "reason", "message"))


def test_apply_actions_collects_failures_and_continues(sut, mocker):
    failing = sut.Action("dismiss", "o/r", 1, "r1", "reason")
    working = sut.Action("delete", "o/r", 1, "c1", "reason", api="pulls/comments/7")
    mocker.patch.object(sut, "apply_action", side_effect=[ConnectionError("gone"), None])

    assert sut.apply_actions([failing, working]) == [(failing, "gone")]


def test_repo_writable_reads_the_push_permission(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd, "api", "repos/o/r"], stdout="true\n")

    assert sut.repo_writable("o/r") is True


def test_repo_writable_is_false_without_push_or_on_failure(sut, bot_cmd, fake_subprocess):
    fake_subprocess.on([bot_cmd, "api", "repos/a/b"], stdout="false\n")
    fake_subprocess.on([bot_cmd, "api", "repos/c/d"], stderr="boom", returncode=1)

    assert sut.repo_writable("a/b") is False
    assert sut.repo_writable("c/d") is False


def test_writable_actions_skips_dismissals_on_a_read_only_repository(sut, mocker):
    calls = mocker.patch.object(sut, "repo_writable", side_effect=lambda repo: repo == "o/writable")
    actions = [
        sut.Action("dismiss", "o/writable", 1, "r1", "reason"),
        sut.Action("dismiss", "o/readonly", 2, "r2", "reason"),
        sut.Action("delete", "o/readonly", 2, "c1", "reason", api="pulls/comments/8"),
    ]

    writable, skipped = sut.writable_actions(actions)

    assert [action.target for action in writable] == ["r1", "c1"]
    assert [action.target for action in skipped] == ["r2"]
    assert calls.call_count == 2


def test_parse_args_defaults_to_a_dry_run(sut):
    args = sut.parse_args([])

    assert (args.owner, args.repo, args.apply, args.limit) == ([], [], False, None)


def test_parse_args_reads_scope_and_apply(sut, tmp_path):
    args = sut.parse_args([
        "--owner",
        "os-autoinst",
        "-R",
        "openSUSE/mtui",
        "--apply",
        "--limit",
        "3",
        "--json",
        str(tmp_path / "p.json"),
    ])

    assert (args.owner, args.repo, args.apply, args.limit) == (["os-autoinst"], ["openSUSE/mtui"], True, 3)


def plan_cycle(sut, mocker, pulls):
    mocker.patch.object(sut, "bot_login", return_value=LOGIN)
    mocker.patch.object(sut, "repo_writable", return_value=True)
    mocker.patch.object(sut, "list_pulls", return_value=pulls)
    mocker.patch.object(sut, "with_comments", side_effect=lambda target, _login: target)


def test_main_prints_the_plan_without_writing(sut, mocker, capsys):
    plan_cycle(
        sut,
        mocker,
        [
            pull(
                sut,
                reviews=[
                    review(sut, "r1", body="old"),
                    review(sut, "r2", body="new", submitted="2026-11-02T00:00:00Z"),
                ],
            )
        ],
    )
    apply = mocker.patch.object(sut, "apply_action")

    assert sut.main([]) == 0
    assert "supersede os-autoinst/openQA#1 r1" in capsys.readouterr().out
    assert not apply.called


def test_main_reports_a_dismissal_it_may_not_write(sut, mocker, capsys):
    reviews = [
        review(sut, "r1", state="CHANGES_REQUESTED", commit="old"),
        review(sut, "r2", state="COMMENTED", commit="h1", submitted="2026-11-02T00:00:00Z"),
    ]
    plan_cycle(sut, mocker, [pull(sut, reviews=reviews)])
    mocker.patch.object(sut, "repo_writable", return_value=False)

    assert sut.main([]) == 0
    assert "skip dismiss os-autoinst/openQA#1 r1" in capsys.readouterr().out


def test_main_reports_an_unreadable_scope(sut, mocker, capsys):
    mocker.patch.object(sut, "bot_login", return_value=LOGIN)
    mocker.patch.object(sut, "list_pulls", side_effect=sut.CleanupError("rate limited"))

    assert sut.main([]) == 2
    assert "error: rate limited" in capsys.readouterr().err


def test_main_skips_pulls_without_actions(sut, mocker, capsys):
    plan_cycle(sut, mocker, [pull(sut, reviews=[review(sut, "r1")])])

    assert sut.main([]) == 0
    assert "plan: 0 actions on 0 pull requests" in capsys.readouterr().out


def test_main_stops_at_the_limit(sut, mocker, capsys):
    pulls = [
        pull(sut, number=number, reviews=[review(sut, "r1"), review(sut, "r2", submitted="2026-11-02T00:00:00Z")])
        for number in (1, 2)
    ]
    plan_cycle(sut, mocker, pulls)

    assert sut.main(["--limit", "1"]) == 0
    assert "plan: 1 actions on 1 pull requests" in capsys.readouterr().out


def test_main_writes_the_plan_as_json(sut, mocker, tmp_path):
    plan_cycle(
        sut, mocker, [pull(sut, reviews=[review(sut, "r1"), review(sut, "r2", submitted="2026-11-02T00:00:00Z")])]
    )

    assert sut.main(["--json", str(tmp_path / "plan.json")]) == 0
    assert json.loads((tmp_path / "plan.json").read_text())[0]["target"] == "r1"


def test_main_applies_and_writes_the_backup(sut, mocker, tmp_path, capsys):
    plan_cycle(
        sut, mocker, [pull(sut, reviews=[review(sut, "r1"), review(sut, "r2", submitted="2026-11-02T00:00:00Z")])]
    )
    apply = mocker.patch.object(sut, "apply_action")

    assert sut.main(["--apply", "--cache", str(tmp_path)]) == 0
    assert apply.call_count == 1
    assert "applied: 1 of 1 actions" in capsys.readouterr().out
    assert list(tmp_path.glob("*/backup.json"))


def test_main_reports_failed_writes_with_a_nonzero_exit(sut, mocker, tmp_path, capsys):
    plan_cycle(
        sut, mocker, [pull(sut, reviews=[review(sut, "r1"), review(sut, "r2", submitted="2026-11-02T00:00:00Z")])]
    )
    mocker.patch.object(sut, "apply_action", side_effect=sut.CleanupError("refused"))

    assert sut.main(["--apply", "--cache", str(tmp_path)]) == 1
    assert "failed supersede os-autoinst/openQA#1 r1: refused" in capsys.readouterr().err


def test_main_apply_without_actions_does_not_write_a_backup(sut, mocker, tmp_path):
    plan_cycle(sut, mocker, [pull(sut, reviews=[review(sut, "r1")])])

    assert sut.main(["--apply", "--cache", str(tmp_path)]) == 0
    assert not list(tmp_path.glob("*/backup.json"))
