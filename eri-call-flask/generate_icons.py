import os
from PIL import Image, ImageDraw, ImageFont

os.makedirs("static", exist_ok=True)


def make_icon(size: int, filename: str) -> None:
    img = Image.new("RGBA", (size, size), "#DA291C")
    draw = ImageDraw.Draw(img)

    pad = int(size * 0.1)
    ring_w = max(4, int(size * 0.035))
    draw.ellipse(
        [pad, pad, size - pad, size - pad],
        fill="#27251F",
        outline="#FFC72C",
        width=ring_w,
    )

    text = "EC"
    font_size = int(size * 0.34)
    try:
        font = ImageFont.truetype("arialbd.ttf", font_size)
    except OSError:
        font = ImageFont.load_default()

    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text(
        ((size - tw) / 2, (size - th) / 2 - size * 0.03),
        text,
        fill="#FFC72C",
        font=font,
    )

    img.save(os.path.join("static", filename), format="PNG")


make_icon(192, "icon-192.png")
make_icon(512, "icon-512.png")
print("Generated static/icon-192.png and static/icon-512.png")