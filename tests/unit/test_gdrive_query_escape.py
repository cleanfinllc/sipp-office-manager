"""A Drive name containing an apostrophe must not break the ``q`` literal."""
from core.providers.storage.gdrive import _q_escape


def test_apostrophe_is_escaped():
    assert _q_escape("Dale's Lawn Care") == "Dale\\'s Lawn Care"


def test_backslash_escaped_before_quote():
    assert _q_escape("a\\b'c") == "a\\\\b\\'c"


def test_plain_name_unchanged():
    assert _q_escape("Panel Polishers") == "Panel Polishers"
