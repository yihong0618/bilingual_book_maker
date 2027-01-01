from test_epub_loader_correctness import _make_loader, _document_texts


def test_accumulation_sends_plain_text_not_html_tags(tmp_path, monkeypatch):
    loader, output = _make_loader(
        tmp_path,
        monkeypatch,
        [
            (
                "a.xhtml",
                [
                    '<span class="toccn" id="chapter_2">Chapter 2: SWITZERLAND: Happiness Is Boredom</span>'
                ],
            )
        ],
    )
    loader.accumulated_num = 100
    loader.make_bilingual_book()
    text = "Chapter 2: SWITZERLAND: Happiness Is Boredom"
    [[submitted]] = loader.translate_model.list_calls
    assert submitted.strip() == text
    body = _document_texts(output)["a.xhtml"]
    assert f"&lt;T&gt;{submitted}&lt;/T&gt;" in body
    assert body.count('id="chapter_2"') == 1
