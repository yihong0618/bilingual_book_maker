from unittest.mock import Mock
import pytest

from book_maker.codex_client import (
    CodexAppServer,
    CodexError,
    CodexQuotaExhausted,
    RateLimits,
)
from book_maker.session_context import checkpoint_handoffs, after_checkpoint
from test_codex_translator import _codex


def test_rollover_fails_after_checkpoint():
    model = _codex(context_compact_at=1)
    model.server.run_turn = Mock(side_effect=["done", CodexQuotaExhausted("weekly")])
    saved = []
    with checkpoint_handoffs(), pytest.raises(CodexQuotaExhausted):
        saved.append(model.translate("a paragraph"))
        after_checkpoint()
    assert saved == ["done"]


def test_only_secondary_window_full():
    limits = RateLimits(
        used_percent=20, secondary_used_percent=100, secondary_resets_at=10000
    )
    model = _codex(["done"], limits)
    model._wait_out_reset = Mock(
        side_effect=lambda limits: model.server.set_limits(None) or True
    )
    assert model.translate("one") == "done"
    model._wait_out_reset.assert_called_once_with(limits)


def test_timeout_on_account_read_retries(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)
    server = CodexAppServer()
    server._write = Mock()
    server._cond.wait_for = Mock(return_value=False)
    original = server.request

    def read(method):
        server.request = lambda method: {}
        return original(method)

    server.request = read
    assert server.ensure_logged_in() is None


def test_lost_connection_is_not_login_failure():
    server = CodexAppServer()
    server.request = Mock(side_effect=CodexError("connection lost"))
    with pytest.raises(CodexError, match="^connection lost$"):
        server.ensure_logged_in()
