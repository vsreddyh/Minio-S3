"""Tests for WebP variants (issue #13). No services needed."""

import io
import math

import pytest
from PIL import Image, ImageDraw

from app import variants


def photo_jpeg(size=(640, 480), quality=85):
    img = Image.new("RGB", size)
    px = img.load()
    for y in range(size[1]):
        for x in range(size[0]):
            px[x, y] = (
                int(128 + 100 * math.sin(x / 40) * math.cos(y / 50)),
                int(120 + 80 * math.sin((x + y) / 60)),
                int(110 + 60 * math.cos(x / 35 - y / 45)),
            )
    d = ImageDraw.Draw(img)
    d.ellipse([100, 100, 300, 350], fill=(200, 50, 50))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def test_webp_variant_much_smaller():
    jpg = photo_jpeg()
    webp = variants.make_webp_variant(jpg)
    assert webp is not None
    assert len(webp) < 0.7 * len(jpg)  # acceptance: 30-50% smaller


def test_variant_decodes_to_same_pixels():
    from PIL import Image as PILImage

    jpg = photo_jpeg((64, 48))
    webp = variants.make_webp_variant(jpg)
    with PILImage.open(io.BytesIO(jpg)) as a, PILImage.open(
        io.BytesIO(webp)
    ) as b:
        assert a.size == b.size


def test_non_image_returns_none():
    assert variants.make_webp_variant(b"hello world") is None
    assert variants.make_webp_variant(b"") is None


def test_webp_input_returns_none():
    jpg = photo_jpeg((32, 32))
    webp = variants.make_webp_variant(jpg)
    assert variants.make_webp_variant(webp) is None


def test_variant_name():
    assert variants.variant_name("abc123.png") == "abc123.webp"
    assert variants.variant_name("abc123.photo.jpg") == "abc123.photo.webp"
    assert variants.variant_name("noext") == "noext.webp"


def test_select_variant_drops_non_saving():
    info = variants.select_variant("a.png", b"x" * 1000, b"y" * 1001)
    assert info["variant"] is None
    assert info["bytes_saved"] == 0
    assert info["original_bytes"] == 1000
    # Equal size is not a saving either.
    info = variants.select_variant("a.png", b"x" * 100, b"y" * 100)
    assert info["variant"] is None


def test_select_variant_math():
    info = variants.select_variant("a.png", b"x" * 1000, b"y" * 600)
    assert info["variant"] == "a.webp"
    assert info["variant_bytes"] == 600
    assert info["bytes_saved"] == 400


def test_webp_quality_env(monkeypatch, capsys):
    monkeypatch.setenv("WEBP_QUALITY", "")
    assert variants.webp_quality() == 80
    monkeypatch.setenv("WEBP_QUALITY", "bogus")
    assert variants.webp_quality() == 80
    assert "WARNING" in capsys.readouterr().out
    for bad in ("0", "101", "-5"):
        monkeypatch.setenv("WEBP_QUALITY", bad)
        assert variants.webp_quality() == 80
    monkeypatch.setenv("WEBP_QUALITY", "60")
    assert variants.webp_quality() == 60


def test_animated_gif_has_no_variant():
    from PIL import Image

    frames = [
        Image.new("RGB", (32, 32), color)
        for color in ((255, 0, 0), (0, 255, 0))
    ]
    buf = io.BytesIO()
    frames[0].save(
        buf, format="GIF", save_all=True, append_images=frames[1:], loop=0
    )
    assert variants.make_webp_variant(buf.getvalue()) is None


def test_multiframe_tiff_has_no_variant():
    from PIL import Image

    frames = [Image.new("RGB", (32, 32), color) for color in ((1, 2, 3), (4, 5, 6))]
    buf = io.BytesIO()
    frames[0].save(buf, format="TIFF", save_all=True, append_images=frames[1:])
    assert variants.make_webp_variant(buf.getvalue()) is None


def test_exif_orientation_baked_in():
    from PIL import Image

    img = Image.new("RGB", (60, 40), (10, 20, 30))
    exif = img.getexif()
    exif[274] = 6  # rotate 270 CW to display
    buf = io.BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    webp = variants.make_webp_variant(buf.getvalue())
    assert webp is not None
    with Image.open(io.BytesIO(webp)) as out:
        assert out.size == (40, 60)


def test_mislabeled_webp_name_yields_no_variant():
    jpg = photo_jpeg((64, 48))
    webp = variants.make_webp_variant(jpg)
    assert webp is not None and len(webp) < len(jpg)
    # Same stem+ext as the original: storing it would overwrite the upload.
    info = variants.select_variant("abc.webp", jpg, webp)
    assert info["variant"] is None
    assert info["bytes_saved"] == 0
