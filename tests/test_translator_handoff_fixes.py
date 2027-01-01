from book_maker.files import sha256_file
from book_maker.session_context import HandoffReport
from test_session_mode_translator import _translator


def test_report_must_belong_to_the_checkpoint(tmp_path, capsys):
    path = tmp_path / "novel_handoff.md"
    writer = _translator(
        ["one", "They walked."], context_compact_at=1, handoff_path=path
    )
    writer.translate("a" * 200)
    digest = sha256_file(path)
    assert writer.handoff_sha256 == digest
    resumed = _translator(handoff_path=path)
    assert resumed.restore_session_handoff(expected_sha256=digest)
    assert resumed.handoff_sha256 == digest and resumed.session.messages()
    HandoffReport(1, "Different run", style_note="Other language").write_snapshot(path)
    for expected in (None, digest):
        clean = _translator(handoff_path=path)
        assert not clean.restore_session_handoff(expected_sha256=expected)
        assert not clean.session.messages() and not clean.handoff_sha256
        assert "starts fresh" in capsys.readouterr().out
