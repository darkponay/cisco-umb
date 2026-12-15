"""English everywhere, as in Cisco PDM (the user's choice), except what the users receive: the
config site, the command line and the jobs' messages are written in English in the code and the
templates, without a translation layer. Only the end-user texts have other languages (the emails
and the answers to email to voicemail, in each user's Unity Connection language): um/texts.py,
tests/test_texts.py."""

from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

import jinja2
from jinja2 import nodes

from ciscoumb.plural import plural
from ciscoumb.web.onlinehelp import HELP_DIR

SRC = Path(__file__).resolve().parents[1] / "src" / "ciscoumb"
TEMPLATES = SRC / "web" / "templates"
# What the translation layer marked texts with, in the code and the templates.
MARKERS = {"_", "N_", "gettext", "ngettext", "npgettext", "pgettext", "page_language"}
# The one module with texts in several languages: what the users receive.
END_USER_TEXTS = "um/texts.py"
LANGUAGES = {"en", "fr", "de", "es"}
# The bridge set aside (src/ciscoumb/bridge/, removed with its modules): its emails' texts.
SET_ASIDE = {"bridge/mime.py"}


def test_the_translation_layer_is_gone():
    assert importlib.util.find_spec("ciscoumb.locale") is None  # the catalogs
    assert importlib.util.find_spec("ciscoumb.i18n") is None
    assert not (SRC / "locale").exists() and not (SRC / "i18n.py").exists()


def test_the_online_help_is_in_english_only():
    # One language: the topics are help/<topic>.html, with no folder per language (no en, fr, de or es).
    # The folder's contents: tests/test_help.py (test_every_topic_is_a_template_of_help).
    assert HELP_DIR == "help"


def called(tree: ast.AST) -> list[tuple[str, int]]:
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if name in MARKERS:
                found.append((name, node.lineno))
    return found


def test_no_code_marks_a_text_for_translation():
    found = [f"{path.relative_to(SRC)}:{line} {name}()" for path in SRC.rglob("*.py")
             for name, line in called(ast.parse(path.read_text(encoding="utf-8")))]
    assert found == []


def test_no_template_marks_a_text_for_translation():
    env = jinja2.Environment()
    found = []
    for path in TEMPLATES.rglob("*.html"):
        tree = env.parse(path.read_text(encoding="utf-8"))
        found += [f"{path.name}:{c.lineno} {c.node.name}()" for c in tree.find_all(nodes.Call)
                  if isinstance(c.node, nodes.Name) and c.node.name in MARKERS]
        found += [f"{path.name}:{f.lineno} |{f.name}" for f in tree.find_all(nodes.Filter) if f.name == "shown"]
    assert found == []


def text_tables(tree: ast.AST) -> list[int]:
    """The lines of the dicts keyed by languages ({"en": …, "fr": …}): texts in several languages."""
    return [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Dict)
            and len({k.value for k in node.keys if isinstance(k, ast.Constant)} & LANGUAGES) >= 2]


def test_only_the_end_user_texts_come_in_other_languages():
    found = [f"{name}:{line}" for path in SRC.rglob("*.py")
             if (name := path.relative_to(SRC).as_posix()) not in {END_USER_TEXTS, *SET_ASIDE}
             for line in text_tables(ast.parse(path.read_text(encoding="utf-8")))]
    assert found == []
    # The check sees a table of texts by language.
    assert text_tables(ast.parse('TEXTS = {"en": {"subject": "Voice message"}, "fr": {"subject": "Message vocal"}}'))


def test_english_plurals():
    assert [plural("{n} entry", "{n} entries", n).format(n=n) for n in (0, 1, 2)] == [
        "0 entries", "1 entry", "2 entries"]
