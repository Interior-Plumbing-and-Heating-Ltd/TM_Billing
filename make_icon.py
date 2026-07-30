"""Generate the desktop app icon (app_icon.ico) — IPH blue tile with 'T&M' / 'IPH'."""
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

IPH = (11, 61, 98, 255)
ACCENT = (232, 121, 43, 255)
WHITE = (255, 255, 255, 255)
S = 256
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle([6, 6, S - 6, S - 6], radius=46, fill=IPH)


def font(path_names, size):
    for p in path_names:
        try:
            return ImageFont.truetype(p, size)
        except Exception:
            continue
    return ImageFont.load_default()


bold = font([r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\segoeuib.ttf"], 104)
reg = font([r"C:\Windows\Fonts\arial.ttf", r"C:\Windows\Fonts\segoeui.ttf"], 42)


def centered(text, fnt, cy, fill):
    b = d.textbbox((0, 0), text, font=fnt)
    w, h = b[2] - b[0], b[3] - b[1]
    d.text(((S - w) / 2 - b[0], cy - h / 2 - b[1]), text, font=fnt, fill=fill)


centered("T&M", bold, 108, WHITE)
centered("IPH", reg, 196, ACCENT)

out = Path(__file__).with_name("app_icon.ico")
img.save(out, sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
print("wrote", out)
