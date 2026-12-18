"""The theme, the window frame, the drawings and the exe's icon file."""
from __future__ import annotations

import re
import struct
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel, QWidget  # noqa: E402

from ds3modmanager.ui import art, theme  # noqa: E402
from ds3modmanager.ui.chrome import Bonfire, PageStack, section  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def styled(qapp):
    """The theme applied to the shared test application, and taken off again."""
    style, palette, font, icon = qapp.style().name(), qapp.palette(), qapp.font(), qapp.windowIcon()
    theme.apply(qapp)
    yield qapp
    qapp.setStyleSheet("")
    qapp.setStyle(style)
    qapp.setPalette(palette)
    qapp.setFont(font)
    qapp.setWindowIcon(icon)


def luminance(colour: str) -> float:
    parts = [c / 255 for c in QColor(colour).getRgb()[:3]]
    r, g, b = (p / 12.92 if p <= .03928 else ((p + .055) / 1.055) ** 2.4 for p in parts)
    return .2126 * r + .7152 * g + .0722 * b


def contrast(a: str, b: str) -> float:
    light, dark = sorted((luminance(a), luminance(b)), reverse=True)
    return (light + .05) / (dark + .05)


# ----- theme -----


def test_text_is_readable_on_every_background_it_is_used_on() -> None:
    for text in (theme.BONE, theme.ASH, theme.GOLD, theme.FLAME, theme.BLOOD):
        for background in (theme.SOOT, theme.STONE, theme.WARM, theme.COOL):
            assert contrast(text, background) >= 4.5, (text, background)
    assert contrast(theme.BONE, theme.SLAB) >= 4.5
    assert contrast("#1b0f06", "#cf6420") >= 4.5  # Launch, at its darkest
    assert contrast("#e6b5a8", "#2a1a17") >= 4.5  # the offline warning


def test_apply_styles_the_application(styled, capfd) -> None:
    assert styled.styleSheet() == theme.STYLE and not styled.windowIcon().isNull()
    box = QWidget()
    label = theme.heading("Title")
    label.setParent(box)
    box.ensurePolished()
    label.ensurePolished()
    assert label.font().pointSize() == 25
    assert "parse" not in capfd.readouterr().err.lower()  # Qt reports a broken style sheet there


def test_a_role_can_change_while_shown(styled) -> None:
    label = theme.heading("x", "cold")
    label.ensurePolished()
    cold = label.palette().windowText().color().name()
    theme.set_role(label, "ready")
    assert (cold, label.palette().windowText().color().name()) == (theme.ASH, theme.FLAME)


def test_headings_and_tooltips_never_render_html() -> None:
    assert "&lt;b&gt;" in theme.tooltip("<b>") and theme.tooltip("a & b").count("&amp;") == 1


# ----- frame -----


@pytest.fixture
def stack(qapp) -> PageStack:
    result = PageStack("9.9.9", QLabel("footer"))
    for name in ("One", "Two", "Three"):
        result.addTab(QLabel(name), name)
    return result


def test_the_menu_and_the_page_stay_together(stack: PageStack) -> None:
    seen: list[int] = []
    stack.currentChanged.connect(seen.append)
    assert (stack.count(), stack.currentIndex(), stack.tabText(2)) == (3, 0, "Three")
    stack.menu.setCurrentRow(1)
    assert stack.currentWidget().text() == "Two"
    stack.setCurrentWidget(stack.widget(2))
    assert stack.menu.currentRow() == 2 and stack.indexOf(stack.widget(2)) == 2
    stack.setCurrentIndex(2)  # already there
    stack.setCurrentIndex(7)  # no such page
    assert seen == [1, 2]


def test_ctrl_tab_goes_round_the_pages(stack: PageStack) -> None:
    for step, expected in ((1, 1), (1, 2), (1, 0), (-1, 2)):
        stack._move(step)
        assert stack.currentIndex() == expected


def test_the_footer_and_version_are_always_there(stack: PageStack) -> None:
    texts = [label.text() for label in stack.findChildren(QLabel)]
    assert "footer" in texts and "Version 9.9.9" in texts


def test_a_section_has_its_title_on_top(qapp) -> None:
    box, layout = section("Backups")
    assert layout.itemAt(0).widget().text() == "Backups" and box.layout() is layout


# ----- drawings -----


def warmth(image: QImage) -> float:
    """How orange a picture is: grey and white count as zero."""
    points = [image.pixelColor(x, y) for x in range(0, image.width(), 6) for y in range(0, image.height(), 6)]
    return sum(p.red() - p.blue() for p in points) / len(points)


def test_the_bonfire_glows_only_when_lit(qapp) -> None:
    fire = Bonfire()
    fire.resize(340, 304)
    cold = warmth(fire.grab().toImage())
    fire.set_lit(True)
    assert fire.lit and warmth(fire.grab().toImage()) > cold + 20


@pytest.mark.parametrize("svg", [art.estus_svg(), art.estus_svg(small=True), art.bonfire_svg(True), art.bonfire_svg(False)])
def test_drawings_use_only_what_they_define(qapp, svg: str) -> None:
    assert set(re.findall(r"url\(#(\w+)\)", svg)) <= set(re.findall(r'id="(\w+)"', svg))
    image = art.render(svg, 64)
    assert any(image.pixelColor(x, 40).alpha() for x in range(64))


# ----- the exe's icon -----


def test_the_icon_file_holds_every_size_and_matches_the_drawing(qapp) -> None:
    data = (ROOT / "assets" / "ds3modmanager.ico").read_bytes()
    reserved, kind, count = struct.unpack_from("<HHH", data)
    assert (reserved, kind, count) == (0, 1, len(art.ICON_SIZES))
    for index, size in enumerate(art.ICON_SIZES):
        width, _h, _c, _r, _p, bits, length, offset = struct.unpack_from("<BBBBHHII", data, 6 + 16 * index)
        picture = QImage.fromData(data[offset:offset + length])
        assert (width or 256, bits, picture.width(), picture.height()) == (size, 32, size, size)
        fresh = art.icon_image(size)  # run tools/make_icon.py if this fails after changing the drawing
        for at in (size // 4, size // 2, size * 3 // 4):
            for a, b in zip(picture.pixelColor(size // 2, at).getRgb(), fresh.pixelColor(size // 2, at).getRgb()):
                assert abs(a - b) <= 6


def test_the_build_uses_the_icon() -> None:
    assert 'icon="assets/ds3modmanager.ico"' in (ROOT / "ds3modmanager.spec").read_text(encoding="utf-8")


def test_the_window_icon_has_every_size(qapp) -> None:
    assert sorted(s.width() for s in art.app_icon().availableSizes()) == sorted(art.ICON_SIZES)
    assert isinstance(QApplication.instance(), QApplication)
