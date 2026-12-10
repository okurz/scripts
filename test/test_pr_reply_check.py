"""Tests for pr-reply-check: the rules that keep a thread reply parseable."""

import pytest


@pytest.fixture
def sut(load_script):
    return load_script("pr-reply-check")


STORY = """Both points stand, so I think this should go rather than be defended. If you know of a writer I
missed, name the scenario and I will re-evaluate against it.
"""

CORRECTED = """Closing this as withdrawn — both points hold.

The 490 was two result-upload chains in the openQA worker, fixed in openQA#7954. Nothing in
os-autoinst writes the same file concurrently.
"""


def rules(findings):
    return [finding.rule for finding in findings]


def test_the_reply_that_started_this_reports_every_defect(sut):
    assert rules(sut.check(STORY)) == [
        "ambiguous-modal",
        "hedged-decision",
        "reader-request",
        "missing-decision",
    ]


def test_a_decisive_reply_passes(sut):
    assert sut.check(CORRECTED) == []


def test_a_pushed_reply_passes(sut):
    assert sut.check("Pushed 6aa37c8c3: the target now reuses YAMLLINT_PATH.\n") == []


def test_a_pronoun_without_a_subject_in_the_closing_paragraph_is_advisory(sut):
    findings = sut.check("Pushed 6aa37c8c3.\n\nThis should be enough for now.\n")
    assert rules(findings) == ["bare-pronoun"]
    assert {finding.severity for finding in findings} == {sut.WARNING}


def test_a_closing_question_is_a_blocker(sut):
    findings = sut.check("Closing as withdrawn.\n\nDo you want me to reopen it?\n")
    assert rules(findings) == ["question-ending"]


def test_a_placeholder_commit_is_a_blocker(sut):
    findings = sut.check("Pending approval: three-line fix.\n\nPushed <sha>: the alternative now matches.\n")
    assert rules(findings) == ["phantom-decision"]


def test_a_deferred_decision_is_not_a_post(sut):
    findings = sut.check("Pending approval: three-line fix in Setup.pm.\n\nThe regex now matches the reason.\n")
    assert rules(findings) == ["missing-decision"]


def test_a_missing_decision_is_a_blocker_unless_allowed(sut):
    body = "The call sites are in autotest.pm only.\n"
    assert rules(sut.check(body)) == ["missing-decision"]
    assert sut.check(body, require_decision=False) == []


def test_the_verb_list_skips_a_modal_with_one_reading(sut):
    assert sut.check("Pushed 6aa37c8c3.\n\nThis must land before the release.\n")[0].rule == "bare-pronoun"


def test_main_reads_the_file_and_fails_on_a_blocker(sut, tmp_path, capsys):
    body = tmp_path / "reply.md"
    body.write_text(STORY, encoding="utf-8")
    assert sut.main([str(body)]) == 1
    assert "ambiguous-modal" in capsys.readouterr().out


def test_main_reads_stdin_and_passes_a_decisive_reply(sut, mocker, capsys):
    mocker.patch("sys.stdin.read", return_value=CORRECTED)
    assert sut.main([]) == 0
    assert "0 blocker(s)" in capsys.readouterr().out


def test_paragraphs_reports_the_first_line_of_each_block(sut):
    assert sut.paragraphs("one\ntwo\n\n\nthree\n\n") == [(1, "one two"), (5, "three")]
