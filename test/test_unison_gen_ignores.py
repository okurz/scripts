"""tests for unison-gen-ignores."""

import io
import sys
from pathlib import Path

SAMPLE_UNISON_OUTPUT = """\
Error in scanning directory:
Permission denied [opendir(/var/spool/postfix/public)]
Permission denied [opendir(/var/spool/postfix/public)])
Permission denied [open(/etc/ssh/ssh_host_rsa_key)]
Error in digesting /boot/grub2/grub.cfg:
/boot/grub2/grub.cfg: Permission denied
Error in digesting /var/lib/wtmpdb/wtmp.db:
/var/lib/wtmpdb/wtmp.db: Permission denied
Synchronization incomplete
"""

EXPECTED_RULES = (
    "ignore = BelowPath {boot/grub2/grub.cfg}\n"
    "ignore = BelowPath {etc/ssh/ssh_host_rsa_key}\n"
    "ignore = BelowPath {var/lib/wtmpdb/wtmp.db}\n"
    "ignore = BelowPath {var/spool/postfix/public}\n"
)


def feed_stdin(monkeypatch, text: str) -> None:
    """Point sys.stdin at the given text."""
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


def test_extract_error_paths_deduplicates_and_sorts_across_both_formats(load_script) -> None:
    module = load_script("unison-gen-ignores")

    assert module.extract_error_paths(SAMPLE_UNISON_OUTPUT) == [
        "/boot/grub2/grub.cfg",
        "/etc/ssh/ssh_host_rsa_key",
        "/var/lib/wtmpdb/wtmp.db",
        "/var/spool/postfix/public",
    ]


def test_extract_error_paths_returns_empty_without_permission_errors(load_script) -> None:
    module = load_script("unison-gen-ignores")

    assert module.extract_error_paths("Synchronization complete\n") == []


def test_to_ignore_rules_strips_root_and_drops_children_of_a_kept_path(load_script) -> None:
    module = load_script("unison-gen-ignores")

    assert module.to_ignore_rules(["/etc/lvm", "/etc/lvm/archive", "/var/spool"]) == [
        "ignore = BelowPath {etc/lvm}",
        "ignore = BelowPath {var/spool}",
    ]


def test_to_ignore_rules_keeps_independent_sibling_paths(load_script) -> None:
    module = load_script("unison-gen-ignores")

    assert module.to_ignore_rules(["/etc/shadow", "/etc/sudoers"]) == [
        "ignore = BelowPath {etc/shadow}",
        "ignore = BelowPath {etc/sudoers}",
    ]


def test_to_ignore_rules_collapses_an_exact_duplicate_path(load_script) -> None:
    module = load_script("unison-gen-ignores")

    assert module.to_ignore_rules(["/etc/shadow", "/etc/shadow"]) == [
        "ignore = BelowPath {etc/shadow}",
    ]


def test_to_ignore_rules_returns_empty_for_no_paths(load_script) -> None:
    module = load_script("unison-gen-ignores")

    assert module.to_ignore_rules([]) == []


def test_main_reads_stdin_and_prints_rules(load_script, capsys, monkeypatch) -> None:
    module = load_script("unison-gen-ignores")
    feed_stdin(monkeypatch, SAMPLE_UNISON_OUTPUT)

    code = module.main([])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == EXPECTED_RULES


def test_main_reads_file_arguments(load_script, capsys, tmp_path: Path) -> None:
    module = load_script("unison-gen-ignores")
    logfile = tmp_path / "unison.log"
    logfile.write_text(SAMPLE_UNISON_OUTPUT, encoding="utf-8")

    code = module.main([str(logfile)])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == EXPECTED_RULES


def test_main_merges_paths_from_multiple_files(load_script, capsys, tmp_path: Path) -> None:
    module = load_script("unison-gen-ignores")
    first = tmp_path / "first.log"
    second = tmp_path / "second.log"
    first.write_text("Permission denied [opendir(/etc/audit)]\n", encoding="utf-8")
    second.write_text("Error in digesting /etc/crontab:\n", encoding="utf-8")

    code = module.main([str(first), str(second)])

    captured = capsys.readouterr()
    assert code == 0
    assert captured.out == ("ignore = BelowPath {etc/audit}\nignore = BelowPath {etc/crontab}\n")


def test_main_reports_a_missing_file_without_traceback(load_script, capsys) -> None:
    module = load_script("unison-gen-ignores")

    code = module.main(["/nonexistent/unison.log"])

    captured = capsys.readouterr()
    assert code == 1
    assert not captured.out
    assert captured.err.startswith("unison-gen-ignores: ")


def test_main_without_permission_errors_prints_nothing(load_script, capsys, monkeypatch) -> None:
    module = load_script("unison-gen-ignores")
    feed_stdin(monkeypatch, "Synchronization complete\n")

    code = module.main([])

    captured = capsys.readouterr()
    assert code == 0
    assert not captured.out
