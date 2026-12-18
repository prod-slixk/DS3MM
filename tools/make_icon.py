"""Draw ``assets/ds3modmanager.ico`` (the exe's icon) from the estus flask in ``ds3modmanager/ui/art.py``.

Run it from the project folder after changing the drawing:  python tools/make_icon.py
"""
from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "assets" / "ds3modmanager.ico"


def ico_bytes() -> bytes:
    """An .ico file holding one PNG per size in ``art.ICON_SIZES``."""
    from PySide6.QtCore import QBuffer, QIODevice

    from ds3modmanager.ui import art

    pictures = []
    for size in art.ICON_SIZES:
        buffer = QBuffer()
        buffer.open(QIODevice.OpenModeFlag.WriteOnly)
        if not art.icon_image(size).save(buffer, "PNG"):
            raise RuntimeError(f"could not draw the {size} pixel icon")
        pictures.append((size, bytes(buffer.data())))
    offset = 6 + 16 * len(pictures)
    entries, data = b"", b""
    for size, png in pictures:
        side = size % 256  # 256 is stored as 0
        entries += struct.pack("<BBBBHHII", side, side, 0, 0, 1, 32, len(png), offset + len(data))
        data += png
    return struct.pack("<HHH", 0, 1, len(pictures)) + entries + data


if __name__ == "__main__":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    sys.path.insert(0, str(ROOT))
    from PySide6.QtGui import QGuiApplication

    app = QGuiApplication([])
    TARGET.parent.mkdir(exist_ok=True)
    TARGET.write_bytes(ico_bytes())
    print(f"Wrote {TARGET} ({TARGET.stat().st_size} bytes)")
