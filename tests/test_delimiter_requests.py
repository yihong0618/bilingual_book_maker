"""A blocked group must not lend its prompt to another worker."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, BrokenBarrierError, Event
from zipfile import ZipFile

import httpx
import pytest
from openai import AuthenticationError

from book_maker.loader.md_loader import MarkdownBatch
from test_epub_loader_correctness import _make_loader
from test_translation_requests import book_loader, endpoint, reply

GROUPS = [["First A.", "First B."], ["Second A.", "Second B.", "Second C."]]


@pytest.mark.parametrize("surface", ["direct", "markdown", "epub"])
@pytest.mark.parametrize("fail_second", [False, True])
def test_overlapping_delimiter_requests(tmp_path, monkeypatch, surface, fail_second):
    first_at_transport = Event()
    second_finished = Event()
    at_transport = Barrier(2, timeout=5)
    captured = {}

    def send(request):
        messages = json.loads(request.content)["messages"]
        user = messages[-1]["content"]
        if "Single." in user:
            captured["single"] = messages
            return reply("Done.")
        first = "First A." in user
        captured[2 if first else 3] = messages
        if first:
            first_at_transport.set()
        try:
            at_transport.wait()
        except BrokenBarrierError:
            pytest.fail("requests did not overlap at the transport")
        if first:
            if not second_finished.wait(5):
                pytest.fail("second request did not finish independently")
        elif fail_second:
            return httpx.Response(401, json={"error": {"message": "bad key"}})
        return reply(" @@ ".join(["Done."] * (2 if first else 3)))

    model = endpoint(
        send, prompt_template="Original {text}", prompt_sys_msg="Standing."
    )
    translate_list = model.translate_list

    def grouped(texts):
        if texts == GROUPS[0]:
            return translate_list(texts)
        assert texts == GROUPS[1]
        assert first_at_transport.wait(5)
        try:
            return translate_list(texts)
        finally:
            second_finished.set()

    monkeypatch.setattr(model, "translate_list", grouped)
    if surface == "direct":
        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = [workers.submit(grouped, group) for group in GROUPS]
            if fail_second:
                with pytest.raises(AuthenticationError):
                    second.result()
            else:
                assert second.result() == ["Done."] * 3
            assert first.result() == ["Done."] * 2
    elif surface == "markdown":
        loader, _ = book_loader(tmp_path, model, "md")
        loader.parallel_workers = 2
        batches = [MarkdownBatch(group) for group in GROUPS]
        if fail_second:
            with pytest.raises(Exception) as raised:
                loader._translate_batches(batches, True)
            assert isinstance(raised.value.__cause__, AuthenticationError)
        else:
            assert loader._translate_batches(batches, True) == [
                ["Done."] * n for n in (2, 3)
            ]
    else:
        loader, output = _make_loader(
            tmp_path,
            monkeypatch,
            [("first.xhtml", GROUPS[0]), ("second.xhtml", GROUPS[1])],
            model=lambda *args, **kwargs: model,
            parallel_workers=2,
        )
        loader.accumulated_num = 1000
        if fail_second:
            with pytest.raises(SystemExit) as raised:
                loader.make_bilingual_book()
            assert raised.value.code == 1
            assert not output.exists()
        else:
            loader.make_bilingual_book()
            with ZipFile(output) as book:
                for name, size in (("first", 2), ("second", 3)):
                    assert book.read(f"EPUB/{name}.xhtml").count(b"Done.") == size

    assert model.translate("Single.") == "Done."
    for size in (2, 3):
        system, user = [message["content"] for message in captured[size]]
        assert user.count("Output EXACTLY") == 1
        assert f"Output EXACTLY {size}" in user
        assert system.count("segments separated by") == 1
        assert f"Input has {size} segments" in system
    assert captured["single"] == [
        {"role": "system", "content": "Standing."},
        {"role": "user", "content": "Original Single."},
    ]


def test_tag_workers_only_send_their_own_chapter_history(tmp_path, monkeypatch):
    both_reading = Barrier(2, timeout=5)
    captured = {}

    def send(request):
        messages = json.loads(request.content)["messages"]
        unit = messages[-1]["content"]
        captured[unit] = messages[1:-1]
        if unit.endswith("first"):
            try:
                both_reading.wait()
            except BrokenBarrierError:
                pytest.fail("chapter translations did not overlap")
        return reply(f"Translation: {unit}")

    model = endpoint(send, context_flag=True, prompt_template="{text}")
    loader, _ = _make_loader(
        tmp_path,
        monkeypatch,
        [
            (f"{chapter}.xhtml", [f"{chapter} first", f"{chapter} next"])
            for chapter in ("one", "two")
        ],
        model=lambda *args, **kwargs: model,
        parallel_workers=2,
        context_flag=True,
    )
    loader.make_bilingual_book()
    for chapter in ("one", "two"):
        assert captured[f"{chapter} next"] == [
            {"role": "user", "content": f"{chapter} first"},
            {"role": "assistant", "content": f"Translation: {chapter} first"},
        ]
    assert model.context_list == model.context_translated_list == []
