from pathlib import Path

from idrive_backup_helper.runlog.append_file import AppendFile


def test_lines_are_readable_before_close_and_appended_after_reopen(
    tmp_path: Path,
) -> None:
    path = tmp_path / "run.log"
    path.write_text("earlier\n", encoding="utf-8")
    log_file = AppendFile(path)
    log_file.write_line("one")
    # Flushed per line, so a monitor that follows the file sees it at once.
    assert path.read_text(encoding="utf-8") == "earlier\none\n"
    log_file.close()
    log_file.write_line("two")
    log_file.close()
    assert path.read_text(encoding="utf-8") == "earlier\none\ntwo\n"
