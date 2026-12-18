"""The app's own drawings as SVG text: the estus flask (app icon) and the bonfire (Profiles page).

Everything here is drawn from scratch for this app; nothing is taken from the game. Keeping the art in code
means the built exe needs no extra data files. ``tools/make_icon.py`` renders the same flask into
``assets/ds3modmanager.ico``.
"""
from __future__ import annotations

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QImage, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)
SMALL_ICON = 32  # up to this size the flask fills the icon and loses its fine detail


def _gradient(kind: str, name: str, stops: list[tuple[float, str, float]], attributes: str) -> str:
    body = "".join(f'<stop offset="{at}" stop-color="{colour}" stop-opacity="{alpha}"/>' for at, colour, alpha in stops)
    return f'<{kind} id="{name}" {attributes}>{body}</{kind}>'


_DOWN = 'x1="0" y1="0" x2="0" y2="1"'
_ACROSS = 'x1="0" y1="0" x2="1" y2="0"'
_DEFS = "<defs>" + "".join([
    _gradient("linearGradient", "tile", [(0, "#2a2a28", 1), (1, "#111211", 1)], _DOWN),
    _gradient("linearGradient", "rim", [(0, "#8d7a50", 1), (1, "#3c3528", 1)], _DOWN),
    _gradient("radialGradient", "glow", [(0, "#ff9a3c", .75), (.45, "#d9601c", .32), (1, "#d9601c", 0)], 'cx=".5" cy=".5" r=".5"'),
    _gradient("linearGradient", "flameOuter", [(0, "#b8380f", 1), (1, "#f07a1e", 1)], _DOWN),
    _gradient("linearGradient", "flameMiddle", [(0, "#ec7a1c", 1), (1, "#ffc04d", 1)], _DOWN),
    _gradient("linearGradient", "flameInner", [(0, "#ffc65a", 1), (1, "#fff3c4", 1)], _DOWN),
    _gradient("linearGradient", "iron", [(0, "#0f0d0c", 1), (.45, "#4b423b", 1), (1, "#171311", 1)], _ACROSS),
    _gradient("linearGradient", "hot", [(0, "#4b423b", 0), (.55, "#c4561a", .55), (1, "#ffb650", .95)], _DOWN),
    _gradient("linearGradient", "ash", [(0, "#77706a", 1), (1, "#2c2927", 1)], _DOWN),
    _gradient("linearGradient", "glass", [(0, "#5d6233", 1), (.35, "#b7a44e", 1), (.7, "#7d7433", 1), (1, "#3b3d1f", 1)], _ACROSS),
    _gradient("radialGradient", "estus", [(0, "#fff6cf", 1), (.3, "#ffcd58", 1), (.68, "#f28a1c", 1), (1, "#a8410b", 1)], 'cx=".5" cy=".62" r=".62"'),
]) + "</defs>"


def _svg(body: str, box: str = "0 0 256 256") -> str:
    return f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{box}">{_DEFS}{body}</svg>'


# ----- the estus flask -----

_TILE = '<rect x="6" y="6" width="244" height="244" rx="46" fill="url(#tile)" stroke="url(#rim)" stroke-width="7"/>'
_FLASK = "M108 92 C108 112 54 122 54 172 C54 212 88 234 128 234 C168 234 202 212 202 172 C202 122 148 112 148 92 Z"
_ESTUS = ("M66 152 C60 160 62 168 62 172 C62 206 92 225 128 225 C164 225 194 206 194 172 C194 166 196 160 190 152 "
          "C170 160 150 146 128 152 C106 158 86 146 66 152 Z")


def estus_svg(*, small: bool = False) -> str:
    """The app icon. ``small`` is the version for 16 to 32 pixels: no tile rim, no cord, a larger flask."""
    edge = 9 if small else 5
    flask = (
        f'<path d="{_FLASK}" fill="url(#glass)" stroke="#2b2a14" stroke-width="{edge}"/>'
        f'<path d="{_ESTUS}" fill="url(#estus)"/>'
        f'<path d="M106 40 L150 40 L147 98 L109 98 Z" fill="url(#glass)" stroke="#2b2a14" stroke-width="{edge}"/>'
        f'<rect x="97" y="26" width="62" height="18" rx="8" fill="url(#glass)" stroke="#2b2a14" stroke-width="{edge}"/>'
    )
    if small:
        return _svg('<rect x="2" y="2" width="252" height="252" rx="44" fill="url(#tile)"/>'
                    '<ellipse cx="128" cy="176" rx="122" ry="80" fill="url(#glow)"/>'
                    '<g transform="translate(128 130) scale(1.12) translate(-128 -130)">' + flask + "</g>")
    return _svg(
        _TILE + '<ellipse cx="128" cy="178" rx="118" ry="84" fill="url(#glow)"/>' + flask +
        '<path d="M76 158 C76 142 92 130 106 122" stroke="#fff4c8" stroke-width="7" stroke-linecap="round" fill="none" opacity=".75"/>'
        '<path d="M103 84 C118 92 138 92 153 84 M104 96 C118 104 138 104 152 96" stroke="#5a3a20" stroke-width="8" '
        'stroke-linecap="round" fill="none"/>'
        '<g fill="#fff6cf" opacity=".8"><circle cx="104" cy="188" r="5"/><circle cx="150" cy="200" r="4"/>'
        '<circle cx="140" cy="176" r="3.2"/></g>'
    )


# ----- the bonfire -----

_FLAME_OUTER = ("M66 214 C44 178 62 146 80 122 C80 142 90 152 98 148 C88 112 112 88 130 50 "
                "C132 86 152 98 158 124 C162 136 162 146 168 142 C176 134 176 120 172 108 C200 140 214 180 190 214 Z")
_FLAME_MIDDLE = ("M82 214 C66 188 78 164 92 146 C94 160 102 166 108 162 C102 134 120 116 130 88 "
                 "C134 116 148 126 150 146 C152 156 156 162 160 156 C166 150 166 144 164 138 C184 162 192 192 174 214 Z")
_FLAME_INNER = ("M100 214 C88 196 98 180 108 168 C110 178 114 180 118 176 C116 158 124 146 130 130 "
                "C136 148 146 158 146 176 C150 178 152 176 154 170 C166 186 168 200 158 214 Z")
_ASH = ('<path d="M34 224 C50 200 84 208 100 198 C118 190 142 190 158 198 C176 208 206 200 222 224 C190 236 66 236 34 224 Z" '
        'fill="url(#ash)"/><path d="M70 214 l22 -7 M150 206 l26 8 M104 222 l30 -3 M176 222 l20 -2" stroke="#b8b0a4" '
        'stroke-width="4" stroke-linecap="round" opacity=".75"/>')
_SPARKS = ('<g fill="#ffb650"><circle cx="76" cy="84" r="2.2"/><circle cx="186" cy="66" r="1.8"/><circle cx="168" cy="34" r="1.5"/>'
           '<circle cx="94" cy="44" r="1.6"/><circle cx="206" cy="108" r="1.6"/><circle cx="58" cy="120" r="1.4"/></g>')
BONFIRE_BOX = (360, 322)  # width and height of the drawing


def _sword(lit: bool) -> str:
    """The coiled sword: a twisted blade, a wide guard and a wrapped grip."""
    centre, top, bottom, turns = 128, -6, 214, 11
    guard = top + 50
    blade = guard + 8
    step = (bottom - blade) / turns
    parts = [f'<path d="M{centre-9} {blade} L{centre+9} {blade} L{centre+6} {bottom} L{centre-6} {bottom} Z" fill="#1a1614"/>']
    for turn in range(turns):
        y = blade + step * turn
        half = 13 - turn * .35
        left, right, inner_left, inner_right = centre - half, centre + half, centre - half * .4, centre + half * .4
        parts.append(
            f'<path d="M{left} {y + step * .95:.1f} C{inner_left:.1f} {y + step * .25:.1f} {inner_right:.1f} {y + step * .5:.1f} '
            f'{right} {y - step * .2:.1f} L{right} {y + step * .35:.1f} C{inner_right:.1f} {y + step * 1.05:.1f} '
            f'{inner_left:.1f} {y + step * .9:.1f} {left} {y + step * 1.5:.1f} Z" fill="url(#iron)" stroke="#0c0a09" stroke-width="1"/>'
        )
    if lit:
        parts.append(f'<path d="M{centre-12} {blade+30} L{centre+12} {blade+30} L{centre+9} {bottom} L{centre-9} {bottom} Z" fill="url(#hot)"/>')
    parts.append(
        f'<path d="M{centre-44} {guard-5} C{centre-20} {guard+3} {centre+20} {guard+3} {centre+44} {guard-5} L{centre+46} {guard+5} '
        f'C{centre+20} {guard+15} {centre-20} {guard+15} {centre-46} {guard+5} Z" fill="url(#iron)" stroke="#a88a55" stroke-width="2.2"/>'
        f'<rect x="{centre-6}" y="{top+10}" width="12" height="{guard-top-8}" rx="3" fill="#3a2d24" stroke="#a88a55" stroke-width="1.8"/>'
        f'<circle cx="{centre}" cy="{top+6}" r="9.5" fill="url(#iron)" stroke="#a88a55" stroke-width="2.2"/>'
    )
    return "".join(parts)


def bonfire_svg(lit: bool) -> str:
    """The bonfire: burning when ``lit``, otherwise the sword standing in cold ash."""
    box = f"-52 -30 {BONFIRE_BOX[0]} {BONFIRE_BOX[1]}"
    if not lit:
        return _svg(_sword(False) + _ASH, box)
    return _svg(
        '<ellipse cx="128" cy="166" rx="176" ry="124" fill="url(#glow)"/>'
        f'<path d="{_FLAME_OUTER}" fill="url(#flameOuter)"/><path d="{_FLAME_MIDDLE}" fill="url(#flameMiddle)"/>'
        + _sword(True) + f'<path d="{_FLAME_INNER}" fill="url(#flameInner)" opacity=".9"/>' + _ASH + _SPARKS, box)


# ----- rendering -----


def render(svg: str, size: int) -> QImage:
    """``svg`` as a square image with a transparent background."""
    image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(Qt.GlobalColor.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    QSvgRenderer(QByteArray(svg.encode())).render(painter, QRectF(0, 0, size, size))
    painter.end()
    return image


def icon_image(size: int) -> QImage:
    return render(estus_svg(small=size <= SMALL_ICON), size)


def app_icon() -> QIcon:
    icon = QIcon()
    for size in ICON_SIZES:
        icon.addPixmap(QPixmap.fromImage(icon_image(size)))
    return icon
