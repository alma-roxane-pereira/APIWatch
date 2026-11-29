"""Asserts that .env.example stays complete.

A setting the code reads but nobody documents is a setting nobody knows they
have. This caught twelve of them at once, including DATABASE_URL - which at
the time was also being ignored by the code that was supposed to use it.

Written as a test rather than a one-off check because the failure mode is
drift: every new setting is one more chance to forget, and the cost of
forgetting is only paid much later by whoever goes looking for a knob that
turns out to exist.
"""

import re
from pathlib import Path

import pytest

from app.config import PROJECT_ROOT, Settings

ENV_EXAMPLE = PROJECT_ROOT / ".env.example"

# Read by the provider SDK straight from the environment rather than through
# Settings, so it is documented without being a declared field.
DOCUMENTED_ELSEWHERE = {"anthropic_api_key"}


def documented_keys() -> set[str]:
    """Every KEY= found in .env.example, including commented-out ones.

    Commented examples count as documentation: DATABASE_URL is shown as a
    commented PostgreSQL line precisely because most instances should not set
    it, and that still tells a reader it exists.
    """
    text = ENV_EXAMPLE.read_text(encoding="utf-8")
    return {
        match.group(1).lower()
        for match in re.finditer(r"^#?\s*([A-Z][A-Z0-9_]*)=", text, re.MULTILINE)
    }


def test_env_example_exists():
    assert ENV_EXAMPLE.is_file(), f"{ENV_EXAMPLE} is missing"


def test_every_setting_is_documented():
    undocumented = sorted(set(Settings.model_fields) - documented_keys())
    assert not undocumented, (
        "These settings are read by the code but absent from .env.example, so "
        f"nobody running this would know they exist: {undocumented}"
    )


def test_nothing_documented_is_unread():
    """The reverse drift: a setting removed from the code but left documented.

    Just as misleading - it reads as a knob that turns nothing.
    """
    unread = sorted(documented_keys() - set(Settings.model_fields) - DOCUMENTED_ELSEWHERE)
    assert not unread, (
        f".env.example documents settings the code no longer reads: {unread}"
    )


def test_no_real_secrets_are_committed():
    """.env.example must stay a template.

    A hash or a signing key pasted in here would be committed, and a committed
    secret is a leaked secret.
    """
    text = ENV_EXAMPLE.read_text(encoding="utf-8")

    for line, value in (
        ("AUTH_PASSWORD_HASH", "AUTH_PASSWORD_HASH="),
        ("JWT_SECRET", "JWT_SECRET="),
        ("ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY="),
    ):
        for found in re.findall(rf"^{value}(.*)$", text, re.MULTILINE):
            assert not found.strip(), (
                f"{line} has a value in .env.example. It is a template that "
                "gets committed; the value belongs in .env, which is ignored."
            )

    assert "$2b$" not in text, "A bcrypt hash is present in .env.example"
