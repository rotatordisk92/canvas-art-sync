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


# ---- recognising a photo among the TV's thumbnails ----------------------------------------
# The TV gives its tiles no names, so a photo is found by how it looks: a 32x18 grey version,
# compared after normalising brightness/contrast (tiles are dimmed in the TV's Delete mode) and
# ignoring the centre (where the TV draws its bin icon). Same photo ≈ 0.01–0.15, different ≥ 0.9
# (even near-identical shots of the same scene), measured on a Hisense CanvasTV. The focused tile is
# enlarged and framed, which costs up to ~0.4; so a match must be both close and clearly the best.
FP_W, FP_H = 32, 18
SAME = 0.6          # at most this far away...
MARGIN = 0.35       # ...and every other tile at least this much (and twice as) far
TWIN = 0.15         # two tiles this close to it are the same picture sent twice: either may go


def fingerprint(img):
    """PIL image or JPEG bytes -> short text."""
    import base64
    if isinstance(img, (bytes, bytearray)):
        img = Image.open(io.BytesIO(img))
    return base64.b64encode(img.convert("L").resize((FP_W, FP_H), Image.BILINEAR).tobytes()).decode()


def _norm(fp):
    import base64
    px = base64.b64decode(fp)
    keep = [v for i, v in enumerate(px)
            if not (FP_W * 0.35 <= i % FP_W < FP_W * 0.65 and FP_H * 0.25 <= i // FP_W < FP_H * 0.75)]
    m = sum(keep) / len(keep)
    sd = (sum((v - m) ** 2 for v in keep) / len(keep)) ** 0.5 or 1
    return [(v - m) / sd for v in keep]


def distance(fp_a, fp_b):
    a, b = _norm(fp_a), _norm(fp_b)
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)
