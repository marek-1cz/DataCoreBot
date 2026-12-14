from PIL import Image
import pathlib

TMP = pathlib.Path(r"C:\Users\marek\AppData\Local\Temp\kilo\shots")
OUT = pathlib.Path(r"C:\Users\marek\Desktop\testa\DataCoreBot\static\img")
mapping = {
    "shot_drive.png": "mobilni_shot_jizda.webp",
    "shot_search.png": "mobilni_shot_linky.webp",
    "shot_login.png": "mobilni_shot_prihlaseni.webp",
}
for src_name, out_name in mapping.items():
    im = Image.open(TMP / src_name).convert("RGB")
    w, h = im.size
    target_w = 556
    target_h = round(h * target_w / w)
    im = im.resize((target_w, target_h), Image.LANCZOS)
    out = OUT / out_name
    im.save(out, "WEBP", quality=82, method=6)
    print(out_name, im.size, out.stat().st_size)
