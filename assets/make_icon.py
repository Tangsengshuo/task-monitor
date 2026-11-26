"""Draw the project icon from geometric primitives at each Windows icon size."""
from pathlib import Path
from PIL import Image, ImageDraw

canvas = Image.new("RGBA", (256, 256))
d = ImageDraw.Draw(canvas)
d.rounded_rectangle((8, 8, 248, 248), radius=52, fill="#172236")
for y, width, color in [(70, 124, "#6ED6BA"), (122, 89, "#A4B9FF"), (174, 111, "#80B5D6")]:
    d.ellipse((47, y, 65, y + 18), fill=color)
    d.rounded_rectangle((82, y, 82 + width, y + 18), radius=9, fill=color)
sizes = [(n, n) for n in (16, 20, 24, 32, 40, 48, 64, 128, 256)]
canvas.save(Path(__file__).resolve().parents[1] / "monitor.ico", sizes=sizes)
