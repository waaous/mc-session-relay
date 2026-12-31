"""Generate the application icon (requires Pillow, not a runtime dependency)."""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter


def make_icon(size: int = 1024) -> Image.Image:
    scale = size / 1024.0

    def s(value: float) -> int:
        return int(round(value * scale))

    image = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    # Vertical gradient inside a rounded square.
    gradient = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    pixels = gradient.load()
    for y in range(size):
        t = y / max(1, size - 1)
        r = int(17 * (1 - t) + 6 * t)
        g = int(35 * (1 - t) + 14 * t)
        b = int(62 * (1 - t) + 30 * t)
        for x in range(size):
            pixels[x, y] = (r, g, b, 255)
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [s(30), s(30), s(994), s(994)], radius=s(205), fill=255
    )
    image.paste(gradient, (0, 0), mask)
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle(
        [s(42), s(42), s(982), s(982)],
        radius=s(195),
        outline=(38, 86, 122, 255),
        width=s(12),
    )

    # Connection line + chevrons.
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    glow_draw = ImageDraw.Draw(glow)
    glow_draw.line([s(360), s(560), s(664), s(560)], fill=(56, 189, 248, 210), width=s(54))
    glow = glow.filter(ImageFilter.GaussianBlur(s(30)))
    image.alpha_composite(glow)
    draw = ImageDraw.Draw(image)
    draw.line([(s(355), s(560)), (s(669), s(560))], fill=(56, 189, 248, 255), width=s(40))
    draw.line([(s(540), s(470)), (s(630), s(560)), (s(540), s(650))], fill=(125, 211, 252, 255), width=s(42), joint="curve")
    draw.line([(s(484), s(470)), (s(394), s(560)), (s(484), s(650))], fill=(125, 211, 252, 255), width=s(42), joint="curve")

    # Left node (tool) and right node (Minecraft server).
    for box, accent in (
        ([s(165), s(325), s(365), s(725)], (14, 116, 144, 255)),
        ([s(659), s(325), s(859), s(725)], (21, 128, 61, 255)),
    ):
        draw.rounded_rectangle(box, radius=s(44), fill=(11, 24, 43, 255), outline=accent, width=s(16))
    # Left: list/terminal lines.
    for index, (x1, x2) in enumerate(((s(205), s(325)), (s(205), s(300)), (s(205), s(320)))):
        y = s(405 + index * 70)
        draw.rounded_rectangle([x1, y - s(11), x2, y + s(11)], radius=s(11), fill=(186, 230, 253, 255))
    draw.ellipse([s(205), s(615), s(239), s(649)], fill=(34, 197, 94, 255))
    draw.rounded_rectangle([s(254), s(621), s(325), s(643)], radius=s(11), fill=(148, 163, 184, 255))
    # Right: heartbeat-like line.
    points = [
        (s(700), s(535)),
        (s(736), s(535)),
        (s(755), s(465)),
        (s(783), s(610)),
        (s(807), s(510)),
        (s(827), s(535)),
    ]
    draw.line(points, fill=(134, 239, 172, 255), width=s(18), joint="curve")
    draw.ellipse([s(704), s(620), s(742), s(658)], fill=(34, 197, 94, 255))
    draw.rounded_rectangle([s(760), s(626), s(820), s(648)], radius=s(11), fill=(148, 163, 184, 255))

    # Small "online" badge.
    draw.ellipse([s(730), s(168), s(894), s(332)], fill=(7, 18, 32, 255))
    draw.ellipse([s(752), s(190), s(872), s(310)], fill=(34, 197, 94, 255))
    draw.line(
        [(s(784), s(250)), (s(808), s(274)), (s(846), s(226))],
        fill=(240, 253, 244, 255),
        width=s(22),
        joint="curve",
    )
    return image


def main() -> None:
    root = Path(__file__).resolve().parent.parent
    assets = root / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    icon = make_icon(1024)
    icon.resize((256, 256), Image.Resampling.LANCZOS).save(assets / "app.png")
    icon.save(
        assets / "app.ico",
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Wrote {assets / 'app.ico'} and {assets / 'app.png'}")


if __name__ == "__main__":
    main()
