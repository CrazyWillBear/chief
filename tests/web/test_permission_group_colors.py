"""The permission group colors: one CSS value for each name, readable in both themes."""

import re

import pytest

from chief.web.assets import STYLES
from chief.web.permission_groups import COLORS

PAIR = r"light-dark\((#[0-9a-f]{6}),(#[0-9a-f]{6})\)"
LEAST = 3.0  # WCAG 2.2, 1.4.11: a graphic against what is beside it


def _luminance(color: str) -> float:
    parts = [int(color[at : at + 2], 16) / 255 for at in (1, 3, 5)]
    red, green, blue = (
        part / 12.92 if part <= 0.04045 else ((part + 0.055) / 1.055) ** 2.4
        for part in parts
    )
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(one: str, other: str) -> float:
    dark, light = sorted((_luminance(one), _luminance(other)))
    return (light + 0.05) / (dark + 0.05)


def _pair(pattern: str) -> tuple[str, str]:
    found = re.search(pattern + PAIR, STYLES)
    assert found, pattern
    return found[1], found[2]


@pytest.mark.parametrize("color", COLORS)
def test_a_color_reads_on_the_page_in_light_and_dark(color: str) -> None:
    # ink is the page's own text color, and what an unknown name falls back to.
    named = "--ink:" if color == "ink" else rf'\[data-color="{color}"\]{{--group:'
    for theme in (0, 1):
        assert _contrast(_pair(named)[theme], _pair("--page:")[theme]) >= LEAST
