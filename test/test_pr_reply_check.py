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


SOURCE = """This modifies `results` from different threads. That probably needs locking. You probably
don't see any problem right now."""

ADDRESSED = """@martchus in [your comment](https://github.com/o/r/pull/1#discussion_r42) you wrote:
> This modifies `results` from different threads […] needs locking

No change: `loader/obs.py:347` hands the pool a copy and folds in the calling thread.
Next: @martchus re-reviews a2f2fac7.
"""


def test_an_addressed_quote_passes(sut):
    assert sut.check(ADDRESSED, require_addressing=True, source=SOURCE) == []


def test_a_reply_that_names_nobody_reports_every_addressing_defect(sut):
    findings = sut.check("No change: nothing to do.\n", require_addressing=True)
    assert rules(findings) == [
        "missing-addressee",
        "missing-quote",
        "missing-permalink",
        "missing-actor",
    ]


def test_an_empty_body_reports_the_addressing_defects(sut):
    assert "missing-addressee" in rules(sut.check("", require_addressing=True))


def test_the_review_id_form_names_the_addressee(sut):
    body = "Re review 6217385326 you wrote:\n> foo bar\n\nNo change: baz.\nNext: nothing for reviewers.\n"
    assert rules(sut.check(body, require_addressing=True)) == ["missing-permalink"]


@pytest.mark.parametrize("sections", [False, True])
def test_two_handles_need_a_section_per_person(sut, sections):
    body = (
        "@a in [c](https://github.com/o/r/pull/1#issuecomment-7) you wrote:\n> foo bar\n\n"
        "No change: baz, also for @b.\n" + ("\n### @b\n\nsame answer.\n" if sections else "") + "Next: @a re-reviews.\n"
    )
    expected = [] if sections else ["multi-handle-unaddressed"]
    assert rules(sut.check(body, require_addressing=True)) == expected


@pytest.mark.parametrize(
    ("quote", "expected"),
    [
        ("> this modifies `results` from different threads", []),
        ("> this rewrites the results from many threads", ["quote-not-verbatim"]),
        ("> …", []),
    ],
)
def test_a_quote_must_be_verbatim_in_the_source(sut, quote, expected):
    body = (
        f"@martchus in [c](https://github.com/o/r/pull/1#discussion_r42) you wrote:\n{quote}\n\n"
        "No change: it is folded in the calling thread.\nNext: nothing for reviewers.\n"
    )
    assert rules(sut.check(body, require_addressing=True, source=SOURCE)) == expected


def test_main_checks_the_quote_against_the_source_file(sut, tmp_path, capsys):
    body = tmp_path / "reply.md"
    body.write_text(ADDRESSED, encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(SOURCE, encoding="utf-8")
    assert sut.main(["--source", str(source), str(body)]) == 0
    assert "0 blocker(s)" in capsys.readouterr().out


def test_main_requires_addressing_only_on_request(sut, tmp_path, capsys):
    body = tmp_path / "reply.md"
    body.write_text("No change: nothing to do.\n", encoding="utf-8")
    assert sut.main([str(body)]) == 0
    assert sut.main(["--addressed", str(body)]) == 1
    assert "missing-addressee" in capsys.readouterr().out


def test_a_nested_reply_skips_only_the_permalink(sut):
    body = (
        "@martchus you wrote:\n> needs locking\n\nNo change: folded in the calling thread.\nNext: @martchus reviews.\n"
    )
    findings = sut.check(body, require_addressing=True)
    assert [(finding.rule, finding.severity) for finding in findings] == [("missing-permalink", sut.WARNING)]
