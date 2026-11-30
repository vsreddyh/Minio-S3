"""Image variants for transfer savings (issue #13).

On upload the original is transcoded to WebP alongside itself: same
dimensions at ~30-50% fewer bytes for photographic content (lossy, so
pixels are close rather than identical). The variant lives next to the
original (`<stem>.webp`), rides the same tiering flow to S3 on promotion,
and is served to browsers that advertise `image/webp` (plain `<img>` does;
`<picture>` with an explicit webp `<source>` is belt-and-braces).

Anything that can go wrong here (non-image upload, corrupt bytes, a variant
that ends up *larger* than a tiny original) results in *no variant* — the
upload itself never fails because of transcoding.
"""

import io
import os

WEBP_QUALITY = "WEBP_QUALITY"

DEFAULT_WEBP_QUALITY = 80


def webp_quality() -> int:
    raw = os.getenv(WEBP_QUALITY)
    if raw is None or not raw.strip():
        return DEFAULT_WEBP_QUALITY
    try:
        value = int(raw.strip())
    except ValueError:
        value = None
    if value is None or not 1 <= value <= 100:
        print(f"WARNING: invalid {WEBP_QUALITY}={raw!r}; using {DEFAULT_WEBP_QUALITY}")
        return DEFAULT_WEBP_QUALITY
    return value


def variant_name(name: str) -> str:
    """Deterministic variant object name: `<stem>.webp`."""
    if not isinstance(name, str) or not name:
        return ""
    stem, dot, _ext = name.rpartition(".")
    if dot and stem:
        return f"{stem}.webp"
    return f"{name}.webp"


def make_webp_variant(data: bytes, quality: int | None = None) -> bytes | None:
    """Transcode image bytes to WebP. Returns None when not possible."""
    if not data:
        return None
    try:
        from PIL import Image
    except ImportError:
        print("WARNING: Pillow is not installed; skipping WebP variant")
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.format == "WEBP":
                return None  # already optimal; nothing to gain
            if getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1:
                # A single-frame WebP would silently drop the animation
                # (GIF, multi-frame TIFF/ICO): different content, not a
                # quality trade-off.
                return None
            from PIL import ImageOps

            img = ImageOps.exif_transpose(img)
            img.load()
            if img.mode in ("RGBA", "LA", "PA"):
                pass  # WebP handles alpha natively
            elif img.mode == "P":
                img = img.convert("RGBA" if "transparency" in img.info else "RGB")
            else:
                img = img.convert("RGB")
            out = io.BytesIO()
            img.save(out, format="WEBP", quality=quality or webp_quality(), method=6)
            return out.getvalue()
    except Exception as e:
        print(f"WARNING: WebP transcode failed ({e}); uploading original only")
        return None


def select_variant(original_name: str, original: bytes, webp: bytes | None) -> dict:
    """Decide what to store. A variant that isn't smaller is dropped —
    reporting (and serving) a bigger 'saving' would be a false claim."""
    info = {
        "variant": None,
        "variant_bytes": 0,
        "original_bytes": len(original or b""),
        "bytes_saved": 0,
    }
    if not webp or len(webp) >= len(original or b""):
        return info
    name = variant_name(original_name)
    if not name or name == original_name:
        # Mislabeled upload (e.g. JPEG bytes named *.webp): the variant put
        # would overwrite the original, so there is no variant.
        print(f"WARNING: variant name collides with original {original_name!r}; skipping variant")
        return info
    info["variant"] = name
    info["variant_bytes"] = len(webp)
    info["bytes_saved"] = len(original) - len(webp)
    return info
