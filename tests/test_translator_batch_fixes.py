import pytest
from book_maker.translator import reasoning
from book_maker.translator.claude_batch import usable_reply
from test_claude_message_batches import (
    FakeAnthropic,
    RefusesThinkingDisabled,
    make_loader,
    output,
    PARAGRAPHS,
)


@pytest.mark.parametrize(
    "reason,text", [("pause_turn", "first"), ("tool_use", "first"), ("end_turn", "  ")]
)
def test_incomplete_answer(reason, text):
    assert not usable_reply(reason, text)


@pytest.mark.parametrize("duplicate", [False, True])
def test_incomplete_download_is_read_again(tmp_path, duplicate):
    class ShortRead(FakeAnthropic):
        reads = 0

        def _results(self, batch_id):
            self.reads += 1
            rows = list(super()._results(batch_id))
            if self.reads == 1:
                return rows[:-1] + ([rows[0]] if duplicate else [])
            return rows

    fake = ShortRead()
    loader = make_loader(tmp_path, fake)
    loader.make_bilingual_book()
    assert fake.reads == 2 and not fake.live and len(fake.created) == 1
    assert all(f"ZH<{p}>" in output(tmp_path) for p in PARAGRAPHS)


def test_live_repair_does_not_lose_later_success(tmp_path, monkeypatch):
    class Mixed(RefusesThinkingDisabled):
        def _results(self, batch_id):
            failed = next(super()._results(batch_id))
            return [failed] + [
                r
                for r in FakeAnthropic._results(self, batch_id)
                if r.custom_id != failed.custom_id
            ]

    monkeypatch.setattr(reasoning, "ANTHROPIC_CONTROLS", reasoning.anthropic_controls())
    fake = Mixed()
    loader = make_loader(tmp_path, fake)
    loader.translate_model.no_thinking = True
    loader.make_bilingual_book()
    assert len(fake.live) == 2
    assert all(f"ZH<{p}>" in output(tmp_path) for p in PARAGRAPHS)


def test_legacy_short_download_is_recovered_without_repaying(tmp_path):
    fake = FakeAnthropic()
    first = make_loader(tmp_path, fake)
    queue = first.translate_model.batch_queue
    first.make_bilingual_book()
    expected = output(tmp_path)
    queue.state["results"].popitem()
    queue._save()

    make_loader(tmp_path, fake).make_bilingual_book()
    assert output(tmp_path) == expected
    assert len(fake.created) == 1 and not fake.live
