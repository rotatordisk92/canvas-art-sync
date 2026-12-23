"""Make a photo fit the TV: 3840x2160 JPEG, upright (EXIF), landscape fills the screen,
portrait is shown whole on a plain background (or skipped)."""
import io

from PIL import Image, ImageOps

try:                                   # iPhone photos (HEIC) when pillow-heif is installed
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

W, H = 3840, 2160


def prepare(data, portrait="fit", background=(0, 0, 0)):
    """-> JPEG bytes, or None when the photo is skipped (portrait == 'skip')."""
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(data)))
    im = im.convert("RGB")
    if im.height > im.width:
        if portrait == "skip":
            return None
        im.thumbnail((W, H), Image.LANCZOS)
        canvas = Image.new("RGB", (W, H), background)
        canvas.paste(im, ((W - im.width) // 2, (H - im.height) // 2))
        im = canvas
    else:
        im = ImageOps.fit(im, (W, H), Image.LANCZOS)
    out = io.BytesIO()
    im.save(out, "JPEG", quality=90, optimize=True)
    return out.getvalue()


# ---- a small picture of what was sent ---------------------------------------------------
# Stored with each sent photo (32x18 grey), so the photos on the TV could be recognised later.
FP_W, FP_H = 32, 18


def fingerprint(img):
    """PIL image or JPEG bytes -> short text."""
    import base64
    if isinstance(img, (bytes, bytearray)):
        img = Image.open(io.BytesIO(img))
    return base64.b64encode(img.convert("L").resize((FP_W, FP_H), Image.BILINEAR).tobytes()).decode()
