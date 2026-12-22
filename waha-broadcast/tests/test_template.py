from pathlib import Path

from broadcast.template import load_template, render_message

TEMPLATE = Path(__file__).resolve().parents[1] / "templates" / "message.en.txt"


def test_real_template_has_no_name_and_is_the_same_for_everyone():
    text = load_template(TEMPLATE)
    named = render_message(text, "Amina Karim")
    empty = render_message(text, "   ")
    # Номер мог сменить владельца: имя из базы в текст не попадает.
    assert named.startswith("Hi👋\n")
    assert "Amina" not in named
    assert empty == named
    assert "{name}" not in named
    assert "{name}" not in empty
    assert "\r" not in named
