"""HEIC/HEIF is the iPhone camera's default format, so for an app built around
photographing pill bottles it is the most likely upload of all. These tests use
real encoded HEIC bytes, not stubs."""

import io

import pytest

from app.ingestion.file_loader import (
    VISION_MAX_DIM_PX,
    UnsupportedFileType,
    load_as_images,
)

pillow_heif = pytest.importorskip("pillow_heif")
from PIL import Image  # noqa: E402  (after importorskip)


def _heic_bytes(width: int, height: int) -> bytes:
    """A real HEIC file, encoded by the same library that reads it back."""
    pillow_heif.register_heif_opener()
    img = Image.new("RGB", (width, height), (200, 40, 40))
    # A couple of blocks so the encoder has something other than flat colour.
    for box in ((0, 0, width // 3, height // 3), (width // 2, height // 2, width, height)):
        img.paste((30, 90, 200), box)
    out = io.BytesIO()
    img.save(out, format="HEIF", quality=70)
    return out.getvalue()


def _dimensions(data: bytes) -> tuple[int, int]:
    with Image.open(io.BytesIO(data)) as img:
        return img.size


@pytest.mark.parametrize("name", ["bottle.heic", "note.HEIC", "scan.heif"])
def test_an_iphone_photo_is_accepted_whatever_the_extension_looks_like(name):
    pages = load_as_images(name, _heic_bytes(800, 600))
    assert len(pages) == 1
    data, mime = pages[0]
    assert mime == "image/jpeg", "the vision API is never sent HEIC"
    assert data[:2] == b"\xff\xd8", "should be real JPEG bytes"


def test_the_photo_still_shows_what_was_photographed():
    pages = load_as_images("bottle.heic", _heic_bytes(800, 600))
    assert _dimensions(pages[0][0]) == (800, 600)


def test_a_full_size_phone_photo_is_downscaled_for_the_vision_api():
    # 12 MP, the sort of thing an iPhone actually produces.
    pages = load_as_images("bottle.heic", _heic_bytes(4032, 3024))
    data, _ = pages[0]
    assert max(_dimensions(data)) == VISION_MAX_DIM_PX
    assert len(data) < 1_500_000, "must fit the vision API's per-image budget"


def test_a_file_that_only_claims_to_be_heic_is_refused_with_advice():
    with pytest.raises(UnsupportedFileType) as err:
        load_as_images("bottle.heic", b"this is not a HEIC file")
    assert "screenshot" in str(err.value).lower()


def test_the_unsupported_message_now_mentions_heic():
    with pytest.raises(UnsupportedFileType) as err:
        load_as_images("notes.docx", b"anything")
    assert "heic" in str(err.value).lower()
