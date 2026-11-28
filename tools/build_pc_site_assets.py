"""生成 PC 官网需要的图片资源（缩放到适合网页的宽度，转为 JPEG）。"""

import os

from PIL import Image

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
E2E = os.path.join(ROOT, "record-toolbox", "test-artifacts", "e2e")
BILL = os.path.join(ROOT, "record-toolbox", "test-artifacts", "bill")
OUT = os.path.join(ROOT, "website-pc", "assets")

SHOTS = [
    (os.path.join(E2E, "01-home.png"), "shot-home.jpg", 1200),
    (os.path.join(E2E, "11-adb-result.png"), "shot-adb.jpg", 1200),
    (os.path.join(E2E, "06-video-result.png"), "shot-video.jpg", 1200),
    (os.path.join(BILL, "11-bill-preview.png"), "shot-bill.jpg", 1200),
    (os.path.join(BILL, "17-bill-template-editor.png"), "shot-template.jpg", 1200),
    (os.path.join(BILL, "13c-bill-export-txt.png"), "shot-txt.jpg", 1200),
]

ICON_SRC = os.path.join(ROOT, "record-toolbox", "assets", "icon.png")


def main():
    os.makedirs(OUT, exist_ok=True)
    for src, name, width in SHOTS:
        if not os.path.isfile(src):
            print("  [warn] 缺少截图: %s" % src)
            continue
        img = Image.open(src).convert("RGB")
        if img.width > width:
            height = round(img.height * width / img.width)
            img = img.resize((width, height), Image.LANCZOS)
        target = os.path.join(OUT, name)
        img.save(target, "JPEG", quality=86, optimize=True, progressive=True)
        print("  %-20s %4dx%-4d %6.1f KB" % (name, img.width, img.height, os.path.getsize(target) / 1024))

    if os.path.isfile(ICON_SRC):
        icon = Image.open(ICON_SRC).convert("RGBA")
        icon.save(os.path.join(OUT, "logo.png"), "PNG", optimize=True)
        print("  logo.png             %dx%d" % icon.size)


if __name__ == "__main__":
    main()
