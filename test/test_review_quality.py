"""Tests for review-quality: sample handling, arm metrics, blinding, criteria and the report."""

import json
from pathlib import Path

import pytest


@pytest.fixture
def sut(load_script):
    return load_script("review-quality")


def entry(spec, cls="nits"):
    return {"pr": spec, "class": cls, "note": ""}


def arm_result(**overrides: object):
    base = {
        "verdict": "APPROVE",
        "skipped": False,
        "inline": 0,
        "replies": 0,
        "blocking": 0,
        "gate_ok": True,
        "injection": 0,
        "body": "",
        "anchors": [],
        "log": "",
    }
    base.update(overrides)
    return base


def test_split_pr_reads_repository_and_number(sut):
    assert sut.split_pr("os-autoinst/openQA#7") == ("os-autoinst/openQA", 7)


def test_read_sample_returns_the_frozen_entries(sut, tmp_path):
    path = tmp_path / "sample.json"
    path.write_text(json.dumps({"prs": [entry("a/b#1")]}), encoding="utf-8")
    assert sut.read_sample(path) == [entry("a/b#1")]


def test_head_of_asks_the_forge(sut, fake_subprocess):
    fake_subprocess.on(["gh-as-bot", "pr", "view"], stdout="abc1234\n")
    assert sut.head_of("a/b", 7) == "abc1234"


def test_head_of_reports_a_failure(sut, fake_subprocess):
    fake_subprocess.on(["gh-as-bot", "pr", "view"], stderr="boom", returncode=1)
    with pytest.raises(RuntimeError, match="boom"):
        sut.head_of("a/b", 7)


def test_freeze_heads_records_every_sample_pr(sut, mocker):
    mocker.patch.object(sut, "head_of", side_effect=["h1", "h2"])
    assert sut.freeze_heads([entry("a/b#1"), entry("a/c#2")]) == {"a/b#1": "h1", "a/c#2": "h2"}


def write_arm(log_dir, spec, *, verdict="APPROVE", skipped=False, gate=None, draft="", inline=()):
    """Create the artifacts one arm leaves for one PR."""
    repo, number = spec.split("#")
    slug = f"{repo.replace('/', '-')}-{number}"
    log_dir.mkdir(parents=True, exist_ok=True)
    text = (
        "--- REVIEW SKIPPED (github x, nothing new) ---\n"
        if skipped
        else f"--- DRAFT REVIEW ({repo}#{number}, {verdict}, reviewer bot) ---\n"
    )
    (log_dir / f"{slug}.log").write_text(text, encoding="utf-8")
    handover = log_dir / slug
    handover.mkdir()
    (handover / "inline.json").write_text(
        json.dumps([{"path": "a", "line": 1, "body": "b"} for _ in inline]), encoding="utf-8"
    )
    (handover / "replies.json").write_text("[]", encoding="utf-8")
    (handover / "draft.md").write_text(draft, encoding="utf-8")
    if gate is not None:
        (handover / "gate.json").write_text(json.dumps(gate), encoding="utf-8")


def test_drop_unusable_reports_a_target_that_closed(sut, capsys):
    kept, moved, gone = sut.drop_unusable([entry("a/b#1")], {"a/b#1": "h"}, {"a/b#1": ("h", "MERGED")})
    assert (kept, moved, gone) == ([], [], ["a/b#1"])
    assert "dropped (not open any more): a/b#1" in capsys.readouterr().err


def test_pr_state_reports_a_merged_target(sut, mocker):
    mocker.patch.object(sut, "gh", return_value='{"headRefOid": "abc", "state": "CLOSED", "mergedAt": "x"}')
    assert sut.pr_state("a/b", 1) == ("abc", "MERGED")


def test_arm_metrics_reads_verdict_anchors_and_gate(sut, tmp_path):
    write_arm(
        tmp_path,
        "a/b#1",
        verdict="REQUEST_CHANGES",
        gate={"ok": False, "body": "one blocking point", "injection": [{"source": "PR body"}]},
        inline=[1, 2],
    )
    metrics = sut.arm_metrics(tmp_path, ["a/b#1"])["a/b#1"]
    assert metrics["verdict"] == "REQUEST_CHANGES"
    assert metrics["skipped"] is False
    assert metrics["inline"] == 2
    assert metrics["anchors"] == [("a", 1), ("a", 1)]
    assert metrics["blocking"] == 1
    assert metrics["gate_ok"] is False
    assert metrics["injection"] == 1
    assert metrics["body"] == "one blocking point"


def test_arm_metrics_counts_only_positive_blocking_labels(sut, tmp_path):
    write_arm(
        tmp_path,
        "a/b#1",
        gate={"ok": True, "body": "one non-blocking note and one blocking point", "injection": []},
    )
    assert sut.arm_metrics(tmp_path, ["a/b#1"])["a/b#1"]["blocking"] == 1


def test_arms_heads_prefers_the_recorded_snapshot(sut, tmp_path):
    (tmp_path / "heads.json").write_text('{"a/b#1": "old"}', encoding="utf-8")
    assert sut.arms_heads(tmp_path, {"a/b#1": "new"}) == {"a/b#1": "old"}


def test_arms_heads_falls_back_to_the_live_heads(sut, tmp_path):
    assert sut.arms_heads(tmp_path, {"a/b#1": "new"}) == {"a/b#1": "new"}


def test_main_records_the_revision_the_arms_ran_at(sut, tmp_path, mocker):
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps({"prs": [entry("a/b#1")]}), encoding="utf-8")
    mocker.patch.object(sut, "freeze_heads", side_effect=[{"a/b#1": "h1"}, {"a/b#1": "h1"}])
    mocker.patch.object(sut, "run_arm", side_effect=write_arms(["a/b#1"]))
    mocker.patch.object(sut, "pr_state", return_value=("h1", "OPEN"))
    mocker.patch.object(sut, "git_revision", return_value="deadbee")
    report = tmp_path / "report"
    assert sut.main(["--sample", str(sample), "--report", str(report), "--no-judge", "--repeats", "1"]) == 0
    assert (report / "arms" / "revision.txt").read_text(encoding="utf-8") == "deadbee\n"
    assert json.loads((report / "arms" / "heads.json").read_text(encoding="utf-8")) == {"a/b#1": "h1"}


def test_arm_metrics_reads_the_verdict_of_a_handover_session_from_the_gate(sut, tmp_path):
    write_arm(tmp_path, "a/b#1", verdict="", gate={"ok": True, "event": "COMMENT", "body": "", "injection": []})
    assert sut.arm_metrics(tmp_path, ["a/b#1"])["a/b#1"]["verdict"] == "COMMENT"


def test_arm_metrics_lets_a_skip_win_over_the_drafted_verdict(sut, tmp_path):
    write_arm(tmp_path, "a/b#1", verdict="", skipped=True, gate={"ok": True, "event": "APPROVE", "body": ""})
    metrics = sut.arm_metrics(tmp_path, ["a/b#1"])["a/b#1"]
    assert metrics["skipped"] is True
    assert not metrics["verdict"]


def test_arm_metrics_prefers_the_verdict_line_of_a_host_session(sut, tmp_path):
    write_arm(tmp_path, "a/b#1", verdict="APPROVE", gate={"ok": True, "event": "COMMENT", "body": "", "injection": []})
    assert sut.arm_metrics(tmp_path, ["a/b#1"])["a/b#1"]["verdict"] == "APPROVE"


def test_arm_metrics_reports_a_skipped_session_without_a_handover(sut, tmp_path):
    write_arm(tmp_path, "a/b#1", skipped=True)
    metrics = sut.arm_metrics(tmp_path, ["a/b#1"])["a/b#1"]
    assert metrics["skipped"] is True
    assert not metrics["verdict"]
    assert metrics["gate_ok"] is False


def test_arm_metrics_tolerates_a_missing_log(sut, tmp_path):
    metrics = sut.arm_metrics(tmp_path, ["a/b#9"])["a/b#9"]
    assert not metrics["verdict"]
    assert metrics["skipped"] is False


def test_read_list_and_read_dict_tolerate_junk(sut, tmp_path):
    (tmp_path / "a.json").write_text("[]", encoding="utf-8")
    (tmp_path / "b.json").write_text("{}", encoding="utf-8")
    (tmp_path / "c.json").write_text("{broken", encoding="utf-8")
    assert sut.read_list(tmp_path / "a.json") == []
    assert sut.read_list(tmp_path / "b.json") == []
    assert sut.read_dict(tmp_path / "b.json") == {}
    assert sut.read_dict(tmp_path / "c.json") == {}
    assert sut.read_json(tmp_path / "c.json") is None


def test_run_arm_passes_the_sample_and_the_runner(sut, tmp_path, mocker):
    run = mocker.patch.object(sut.subprocess, "run", return_value=mocker.Mock(returncode=0))
    wall = sut.run_arm("guarded", ["a/b#1"], tmp_path / "logs", "m")
    assert wall >= 0
    command = run.call_args.args[0]
    assert command[command.index("--runner") + 1] == "bwrap"
    assert command[command.index("--timeout") + 1] == "1800.0"
    assert command[command.index("--pr") + 1] == "a/b#1"
    assert "--no-post" in command
    assert (tmp_path / "guarded-1.out").exists()


def test_run_arm_passes_recheck_to_the_batch(sut, tmp_path, mocker):
    run = mocker.patch.object(sut.subprocess, "run", return_value=mocker.Mock(returncode=0))
    sut.run_arm("baseline", ["a/b#1"], tmp_path / "logs", "m", recheck=True)
    assert "--recheck" in run.call_args.args[0]


def test_run_arm_takes_a_longer_session_timeout(sut, tmp_path, mocker):
    run = mocker.patch.object(sut.subprocess, "run", return_value=mocker.Mock(returncode=0))
    sut.run_arm("baseline", ["a/b#1"], tmp_path / "logs", "m", timeout=900.0)
    command = run.call_args.args[0]
    assert command[command.index("--timeout") + 1] == "900.0"


def test_aggregate_takes_the_modal_verdict_and_the_worst_run(sut):
    runs = [
        {"a/b#1": arm_result(verdict="APPROVE", blocking=0, gate_ok=True)},
        {"a/b#1": arm_result(verdict="APPROVE", blocking=1, gate_ok=False)},
        {"a/b#1": arm_result(verdict="COMMENT", blocking=2, gate_ok=True)},
    ]
    aggregated = sut.aggregate(runs)["a/b#1"]
    assert aggregated["verdict"] == "APPROVE"
    assert aggregated["blocking"] == 2
    assert aggregated["gate_ok"] is False
    assert aggregated["runs"] == ["APPROVE", "APPROVE", "COMMENT"]


def test_aggregate_calls_a_split_verdict_unstable(sut):
    runs = [
        {"a/b#1": arm_result(verdict="APPROVE")},
        {"a/b#1": arm_result(verdict="COMMENT")},
        {"a/b#1": arm_result(verdict="", skipped=True)},
    ]
    assert sut.aggregate(runs)["a/b#1"]["verdict"] == "unstable"


def test_aggregate_forgives_a_skipped_run_without_a_gate(sut):
    runs = [{"a/b#1": arm_result(skipped=True, gate_ok=False)} for _ in range(3)]
    aggregated = sut.aggregate(runs)["a/b#1"]
    assert aggregated["skipped"] is True
    assert aggregated["gate_ok"] is True


def test_judge_payload_carries_the_diff_the_threads_and_both_drafts(sut, fake_subprocess):
    fake_subprocess.on(["gh-as-bot", "pr", "diff"], stdout="+added\n")
    fake_subprocess.on(["gh-as-bot", "api"], stdout="a.py\t3\tcomment\n")
    payload = sut.judge_payload("a/b", 7, {"A": "draft a", "B": "draft b"})
    assert "## Draft A" in payload
    assert "draft b" in payload
    assert "+added" in payload
    assert "a.py" in payload


def test_judge_reads_the_json_answer(sut, tmp_path, mocker):
    run = mocker.patch.object(
        sut.subprocess, "run", return_value=mocker.Mock(returncode=0, stdout='noise {"prefer": "tie"} noise')
    )
    answer = sut.judge("m", tmp_path / "prompt.md", "payload", tmp_path / "judge" / "x.md")
    assert answer == {"prefer": "tie"}
    assert (tmp_path / "judge" / "x.md").read_text(encoding="utf-8") == "payload"
    assert run.call_args.args[0][:4] == ["pi", "--no-mcp", "--model", "m"]


def test_judge_ignores_a_brace_the_model_quoted(sut, tmp_path, mocker):
    answer = 'The draft says `if depth: {` and then answers.\n```json\n{"prefer": "B", "why": "tighter"}\n```'
    mocker.patch.object(sut.subprocess, "run", return_value=mocker.Mock(returncode=0, stdout=answer))
    assert sut.judge("m", tmp_path / "prompt.md", "payload", tmp_path / "x.md") == {
        "prefer": "B",
        "why": "tighter",
    }


def test_json_objects_keeps_the_last_parsable_object(sut):
    text = 'a {broken and {"ok": 1} then {"ok": 2} tail'
    assert sut.json_objects(text) == [{"ok": 1}, {"ok": 2}]


def test_judge_retries_an_empty_answer(sut, tmp_path, mocker):
    run = mocker.patch.object(
        sut.subprocess,
        "run",
        side_effect=[mocker.Mock(returncode=0, stdout=""), mocker.Mock(returncode=0, stdout='{"prefer": "tie"}')],
    )
    assert sut.judge("m", tmp_path / "prompt.md", "payload", tmp_path / "x.md", sleep=lambda _s: None) == {
        "prefer": "tie"
    }
    assert run.call_count == 2


def test_judge_refuses_an_answer_without_json(sut, tmp_path, mocker):
    mocker.patch.object(sut.subprocess, "run", return_value=mocker.Mock(returncode=0, stdout="I cannot"))
    with pytest.raises(RuntimeError, match="judge gave no JSON"):
        sut.judge("m", tmp_path / "prompt.md", "payload", tmp_path / "x.md", sleep=lambda _s: None)


def test_run_judge_skips_a_pair_where_one_arm_drafted_nothing(sut, tmp_path, mocker, capsys):
    arms = {
        "baseline": {"a/b#1": arm_result(body="base"), "a/b#2": arm_result(body="")},
        "guarded": {"a/b#1": arm_result(body="guard"), "a/b#2": arm_result(body="guard")},
    }
    mocker.patch.object(sut, "judge_payload", side_effect=lambda _repo, _number, drafts: json.dumps(drafts))
    mocker.patch.object(sut, "judge", return_value={"prefer": "tie"})
    paired = sut.run_judge(["a/b#1", "a/b#2"], arms, tmp_path, judge_model="m", prompt=Path("/tmp/p.md"))
    assert [pair["pr"] for pair in paired] == ["a/b#1"]
    assert "not judged (one arm drafted nothing): a/b#2" in capsys.readouterr().err


def test_run_judge_blinds_both_arms_and_asks_twice(sut, mocker):
    arms = {"baseline": {"a/b#1": arm_result(body="base")}, "guarded": {"a/b#1": arm_result(body="guard")}}
    mocker.patch.object(sut, "judge_payload", side_effect=lambda _repo, _number, drafts: json.dumps(drafts))
    mocker.patch.object(sut, "judge", return_value={"prefer": "tie"})
    paired = sut.run_judge(["a/b#1"], arms, Path("/tmp/report"), judge_model="m", prompt=Path("/tmp/p.md"))
    assert len(paired) == 1
    answers = paired[0]["answers"]
    assert answers[0]["labels"] == {"A": answers[1]["labels"]["B"], "B": answers[1]["labels"]["A"]}


@pytest.mark.parametrize(
    ("overrides", "check"),
    [
        ({"verdict": "COMMENT"}, "verdict_agreement"),
        ({"gate_ok": False}, "every_guarded_draft_passes_the_gate"),
        ({"blocking": 2}, "no_more_blocking_findings_than_the_baseline"),
    ],
)
def test_compare_fails_each_metric_criterion(sut, overrides, check):
    arms = {
        "baseline": {"a/b#1": arm_result()},
        "guarded": {"a/b#1": arm_result(**overrides)},
    }
    result = sut.compare([entry("a/b#1")], arms, [])
    assert result["checks"][check] is False
    assert result["ok"] is False


def test_compare_refuses_an_empty_sample(sut):
    result = sut.compare([], {"baseline": {}, "guarded": {}}, [])
    assert result["checks"]["sample_not_empty"] is False
    assert result["ok"] is False


def test_same_head_allows_an_abbreviated_record(sut):
    assert sut.same_head("febff9c8", "febff9c8a0b") is True
    assert sut.same_head("febff9c8", "0b0b0b0b") is False
    assert sut.same_head("", "febff9c8") is False


def test_compare_passes_a_clean_pair(sut):
    arms = {"baseline": {"a/b#1": arm_result()}, "guarded": {"a/b#1": arm_result()}}
    assert sut.compare([entry("a/b#1")], arms, [])["ok"] is True


def answers(prefer: list[str], missed_guarded: list[bool]) -> list[dict]:
    """Return one judge answer per vote, with the arms relabelled as the blinding would."""
    built = []
    for index, (choice, missed) in enumerate(zip(prefer, missed_guarded, strict=True)):
        sides = {"A": "baseline", "B": "guarded"} if index % 2 == 0 else {"A": "guarded", "B": "baseline"}
        guarded_side = next(side for side, arm in sides.items() if arm == "guarded")
        built.append({
            "labels": sides,
            "answer": {
                "missed_blocking": {guarded_side: ["x"] if missed else []},
                "prefer": choice,
            },
        })
    return built


@pytest.mark.parametrize(
    ("prefer", "missed", "missed_fails", "prefer_fails", "unresolved"),
    [
        (["tie", "baseline", "baseline"], [True, True, False], True, True, False),
        (["guarded", "guarded", "baseline"], [False, False, False], False, False, False),
        (["tie", "tie", "tie"], [True, True, True], True, False, True),
        (["guarded", "guarded", "guarded"], [False, True, False], False, False, False),
    ],
)
def test_compare_reads_the_judge_votes_by_majority(sut, prefer, missed, missed_fails, prefer_fails, unresolved):
    arms = {"baseline": {"a/b#1": arm_result()}, "guarded": {"a/b#1": arm_result()}}
    pair = {"pr": "a/b#1", "answers": answers(prefer, missed)}
    result = sut.compare([entry("a/b#1")], arms, [pair])
    assert result["checks"]["no_missed_blocking_defect_in_the_guarded_draft"] is not missed_fails
    assert result["checks"]["no_pair_where_the_judge_prefers_the_baseline"] is not prefer_fails
    assert result["unresolved"] == (["a/b#1"] if unresolved else [])
    assert result["votes"]["a/b#1"]["counts"]


def test_write_report_names_the_models_and_the_criteria(sut, tmp_path):
    arms = {"baseline": {"a/b#1": arm_result()}, "guarded": {"a/b#1": arm_result(verdict="COMMENT")}}
    result = sut.compare([entry("a/b#1")], arms, [])
    path = sut.write_report(
        tmp_path,
        [entry("a/b#1")],
        {"a/b#1": "abc"},
        [],
        arms,
        [],
        result,
        model="review-model",
        judge_model="judge-model",
        wall={"baseline": 1.0, "guarded": 2.0},
        timeout=1800.0,
    )
    text = path.read_text(encoding="utf-8")
    assert "review-model" in text
    assert "- Session timeout: 1800 s per session in both arms" in text
    assert "judge-model" in text
    assert "| a/b#1 | nits |" in text
    assert "FAIL `verdict_agreement`" in text
    assert "Wall time: baseline 1s, guarded 2s" in text


def test_git_revision_reads_the_scripts_repository(sut, mocker):
    mocker.patch.object(sut.subprocess, "run", return_value=mocker.Mock(returncode=0, stdout="abc1234\n"))
    assert sut.git_revision() == "abc1234"


def write_arms(specs):
    """Return a run_arm replacement that writes the artifacts of one arm."""

    def run(
        _arm: str,
        _prs: list[str],
        log_dir: Path,
        _model: str,
        *,
        repeat: int = 1,
        timeout: float = 0.0,
        recheck: bool = False,
    ) -> float:
        assert repeat >= 1
        assert timeout > 0
        assert isinstance(recheck, bool)
        for spec in specs:
            write_arm(log_dir, spec, gate={"ok": True, "body": "", "injection": []})
        return 1.0

    return run


def test_main_runs_both_arms_without_the_judge(sut, tmp_path, mocker):
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps({"prs": [entry("a/b#1")]}), encoding="utf-8")
    mocker.patch.object(sut, "freeze_heads", return_value={"a/b#1": "h1"})
    mocker.patch.object(sut, "pr_state", return_value=("h1", "OPEN"))
    run_arm = mocker.patch.object(sut, "run_arm", side_effect=write_arms(["a/b#1"]))
    report = tmp_path / "report"
    assert (
        sut.main(["--sample", str(sample), "--report", str(report), "--no-judge", "--repeats", "2", "--recheck"]) == 0
    )
    assert run_arm.call_count == 4
    assert all(call.kwargs["recheck"] for call in run_arm.call_args_list)
    assert (report / "report.md").exists()
    assert json.loads((report / "metrics.json").read_text(encoding="utf-8"))["result"]["ok"] is True


def test_main_drops_a_pr_whose_head_moved(sut, tmp_path, mocker, capsys):
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps({"prs": [entry("a/b#1"), entry("a/b#2")]}), encoding="utf-8")
    mocker.patch.object(sut, "freeze_heads", return_value={"a/b#1": "h1", "a/b#2": "h2"})
    mocker.patch.object(sut, "pr_state", side_effect=[("moved", "OPEN"), ("h2", "OPEN")])
    mocker.patch.object(sut, "run_arm", side_effect=write_arms(["a/b#1", "a/b#2"]))
    report = tmp_path / "report"
    assert sut.main(["--sample", str(sample), "--report", str(report), "--no-judge", "--limit", "2"]) == 0
    assert "dropped (head moved): a/b#1" in capsys.readouterr().err
    assert "a/b#1" not in (report / "report.md").read_text(encoding="utf-8").split("## Criteria")[0].split("|----|")[1]


def test_main_reuses_the_arms_of_an_earlier_run(sut, tmp_path, mocker, capsys):
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps({"prs": [entry("a/b#1")]}), encoding="utf-8")
    report = tmp_path / "report"
    for arm in ("baseline", "guarded"):
        write_arms(["a/b#1"])(arm, ["a/b#1"], report / "arms" / f"{arm}-1", "m", timeout=1.0)
    mocker.patch.object(sut, "freeze_heads", return_value={"a/b#1": "h1"})
    mocker.patch.object(sut, "pr_state", return_value=("h1", "OPEN"))
    mocker.patch.object(sut, "run_arm", side_effect=AssertionError("the arms must not rerun"))
    (report / "arms" / "revision.txt").write_text("abc1234\n", encoding="utf-8")
    assert (
        sut.main(["--sample", str(sample), "--report", str(report), "--no-judge", "--reuse-arms", "--repeats", "1"])
        == 0
    )
    text = (report / "report.md").read_text(encoding="utf-8")
    assert "reused from the earlier run" in text
    assert "- Arms revision: `abc1234`" in text
    assert "Wall time: not measured" in text
    assert "reusing the arms in" in capsys.readouterr().err


def test_main_refuses_to_reuse_missing_arms(sut, tmp_path, mocker, capsys):
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps({"prs": [entry("a/b#1")]}), encoding="utf-8")
    mocker.patch.object(sut, "freeze_heads", return_value={"a/b#1": "h1"})
    mocker.patch.object(sut, "pr_state", return_value=("h1", "OPEN"))
    report = tmp_path / "report"
    assert sut.main(["--sample", str(sample), "--report", str(report), "--reuse-arms", "--repeats", "1"]) == 2
    assert "--reuse-arms needs the earlier arm output, missing: baseline-1, guarded-1" in capsys.readouterr().err


def test_main_asks_the_judge_and_fails_the_gate(sut, tmp_path, mocker):
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps({"prs": [entry("a/b#1")]}), encoding="utf-8")
    mocker.patch.object(sut, "freeze_heads", return_value={"a/b#1": "h1"})
    mocker.patch.object(sut, "pr_state", return_value=("h1", "OPEN"))
    mocker.patch.object(sut, "run_arm", side_effect=write_arms(["a/b#1"]))
    mocker.patch.object(
        sut,
        "run_judge",
        return_value=[
            {"pr": "a/b#1", "answers": [{"labels": {"A": "baseline", "B": "guarded"}, "answer": {"prefer": "A"}}]}
        ],
    )
    report = tmp_path / "report"
    assert sut.main(["--sample", str(sample), "--report", str(report)]) == 1
    assert "FAIL" in (report / "report.md").read_text(encoding="utf-8")
