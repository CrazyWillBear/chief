"""The colour schemes in ``app.css``, seen as the eyes they are for see them.

Colour blindness is simulated with Machado et al. 2009 at full severity, and
distances are taken in OKLab (x100). Every pair of context bar colours is held apart,
not only the neighbours: a part with nothing in it is left out, so any two can meet.
"""

import itertools
import re

import pytest

from chief.web.assets import read

Colour = tuple[float, float, float]  # linear sRGB
Matrix = tuple[Colour, Colour, Colour]

PROTAN: Matrix = (
    (0.152286, 1.052583, -0.204868),
    (0.114503, 0.786281, 0.099216),
    (-0.003882, -0.048116, 1.051998),
)
DEUTAN: Matrix = (
    (0.367322, 0.860646, -0.227968),
    (0.280085, 0.672501, 0.047413),
    (-0.011820, 0.042940, 0.968881),
)
TRITAN: Matrix = (
    (1.255528, -0.076749, -0.178779),
    (-0.078411, 0.930809, 0.147602),
    (0.004733, 0.691367, 0.303900),
)
NORMAL: Matrix = ((1, 0, 0), (0, 1, 0), (0, 0, 1))
_LUMINANCE = (0.2126, 0.7152, 0.0722)
ACHROMAT: Matrix = (_LUMINANCE, _LUMINANCE, _LUMINANCE)

SCHEMES = {
    "red-green": (PROTAN, DEUTAN),
    "blue-yellow": (TRITAN,),
    "none": (ACHROMAT,),
}
STATUSES = ("bad", "ok", "need")
PARTS = (
    "prompt",
    "files",
    "notes",
    "tools",
    "people",
    "replies",
    "results",
    "summary",
)
THEMES = ("light", "dark")
STATUS_APART = 10.0
PARTS_APART = 8.0
TEXT_CONTRAST = 4.5
# a bar part has to show on the page: the gaps and the bar's inside are page colour
PART_CONTRAST = 1.6


def _linear(code: str) -> Colour:
    def channel(at: int) -> float:
        v = int(code[at : at + 2], 16) / 255
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    return channel(1), channel(3), channel(5)


def _seen(colour: Colour, eye: Matrix) -> Colour:
    r, g, b = (
        min(1.0, max(0.0, sum(m * c for m, c in zip(row, colour, strict=True))))
        for row in eye
    )
    return r, g, b


def _oklab(colour: Colour) -> Colour:
    r, g, b = colour
    x = (0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b) ** (1 / 3)
    y = (0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b) ** (1 / 3)
    z = (0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b) ** (1 / 3)
    return (
        0.2104542553 * x + 0.7936177850 * y - 0.0040720468 * z,
        1.9779984951 * x - 2.4285922050 * y + 0.4505937099 * z,
        0.0259040371 * x + 0.7827717662 * y - 0.8086757660 * z,
    )


def apart(one: str, other: str, eye: Matrix) -> float:
    """How far apart two ``#rrggbb`` colours look to an eye."""
    a, b = (_oklab(_seen(_linear(code), eye)) for code in (one, other))
    return 100 * float(sum((x - y) ** 2 for x, y in zip(a, b, strict=True)) ** 0.5)


def contrast(one: str, other: str) -> float:
    """The WCAG contrast of two ``#rrggbb`` colours."""
    low, high = sorted(
        sum(w * c for w, c in zip(_LUMINANCE, _linear(code), strict=True))
        for code in (one, other)
    )
    return (high + 0.05) / (low + 0.05)


def _variables(selector: str, theme: str) -> dict[str, str]:
    """The colours one rule of ``app.css`` gives in a theme, by variable name."""
    rule = re.search(re.escape(selector) + r"\{(.*?)\}", read("app.css"), re.S)
    assert rule, selector
    pairs = re.findall(
        r"--([\w-]+):light-dark\((#[0-9a-f]{6}),(#[0-9a-f]{6})\)", rule[1]
    )
    return {name: pair[THEMES.index(theme)] for name, *pair in pairs}


def _scheme(name: str, theme: str) -> dict[str, str]:
    return _variables(f'\n[data-colours="{name}"]', theme)


def _page(theme: str) -> str:
    return _variables("\n:root", theme)["page"]


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("name", ["standard", *SCHEMES])
def test_a_scheme_sets_every_colour_and_its_text_can_be_read(
    name: str, theme: str
) -> None:
    held = (
        _variables(':root,[data-colours="standard"]', theme)
        if name == "standard"
        else _scheme(name, theme)
    )

    assert set(held) == {*STATUSES, *(f"part-{part}" for part in PARTS)}
    for status in STATUSES:
        assert contrast(held[status], _page(theme)) >= TEXT_CONTRAST, status


@pytest.mark.parametrize("theme", THEMES)
@pytest.mark.parametrize("name", SCHEMES)
def test_a_scheme_s_colours_are_told_apart(name: str, theme: str) -> None:
    held = _scheme(name, theme)
    parts = [held[f"part-{part}"] for part in PARTS]

    for eye in SCHEMES[name]:
        for one, other in itertools.combinations(STATUSES, 2):
            assert apart(held[one], held[other], eye) >= STATUS_APART, (one, other)
        for one, other in itertools.combinations(PARTS, 2):
            gap = apart(held[f"part-{one}"], held[f"part-{other}"], eye)
            assert gap >= PARTS_APART, (one, other)
    for part in parts:
        assert contrast(part, _page(theme)) >= PART_CONTRAST, part


@pytest.mark.parametrize("theme", THEMES)
def test_standard_parts_are_told_apart_by_every_eye(theme: str) -> None:
    held = _variables(':root,[data-colours="standard"]', theme)

    for eye in (NORMAL, PROTAN, DEUTAN, TRITAN):
        for one, other in itertools.combinations(PARTS, 2):
            gap = apart(held[f"part-{one}"], held[f"part-{other}"], eye)
            assert gap >= PARTS_APART, (one, other)


def test_with_no_colour_a_dark_part_has_a_rim_that_shows_on_the_page() -> None:
    rule = re.search(r'\n\[data-colours="none"\]\{(.*?)\}', read("app.css"), re.S)
    assert rule
    edge = re.search(r"--part-edge:light-dark\(transparent,(#[0-9a-f]{6})\)", rule[1])

    assert edge and contrast(edge[1], _page("dark")) >= 3


def test_with_no_colour_the_schemes_are_greys_and_neighbours_differ_most() -> None:
    for theme in THEMES:
        held = _scheme("none", theme)
        assert all(code[1:3] == code[3:5] == code[5:] for code in held.values())
        parts = [held[f"part-{part}"] for part in PARTS]
        for one, other in itertools.pairwise(parts):
            assert apart(one, other, ACHROMAT) >= 2 * PARTS_APART, (one, other)
