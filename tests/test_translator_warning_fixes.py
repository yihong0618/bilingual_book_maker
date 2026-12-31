import pytest

from test_translation_requests import endpoint, reply


@pytest.mark.parametrize(
    "answer",
    [
        "抱歉，我不能提供这本书的完整翻译。",
        "I'm sorry, but I can’t provide that translation.",
        "long " * 600,
    ],
    ids=["zh", "en", "long"],
)
@pytest.mark.parametrize("grouped", [False, True])
def test_warns_once_and_keeps_the_answer(answer, grouped, capsys):
    calls = []

    def send(request):
        calls.append(request)
        return reply("good @@ " + answer if grouped else answer)

    model = endpoint(send)
    title = "The Waste Land"
    if grouped:
        assert model.translate_list(["Other", title]) == ["good", answer.strip()]
    else:
        assert model.translate(title).strip() == answer.strip()
    assert len(calls) == 1
    lines = [s for s in capsys.readouterr().out.splitlines() if title in s]
    assert len(lines) == 1 and "Other" not in lines[0]


@pytest.mark.parametrize(
    "answer",
    ["I cannot swim.", "As an AI researcher, I read a lot.", "《荒原》", "a" * 150],
)
def test_does_not_warn_on_dialogue_or_normal_titles(answer, capsys):
    model = endpoint(lambda _: reply(answer))
    assert model.translate("The Waste Land") == answer
    assert "The Waste Land" not in capsys.readouterr().out


@pytest.mark.parametrize("grouped", [False, True])
def test_long_paragraph_refusal(grouped, capsys):
    paragraph = "Ordinary prose. " * 8
    answer = "I'm sorry, but I can’t provide that translation."
    calls = []

    def send(request):
        calls.append(request)
        return reply("good @@ " + answer if grouped else answer)

    model = endpoint(send)
    if grouped:
        assert model.translate_list(["Other", paragraph]) == ["good", answer]
    else:
        assert model.translate(paragraph) == answer
    assert len(calls) == 1
    assert capsys.readouterr().out.count("possible refusal") == 1
