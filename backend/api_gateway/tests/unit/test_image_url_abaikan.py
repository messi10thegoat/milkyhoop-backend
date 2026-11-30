"""BUG-478 ikutan: POST/PUT /items mengabaikan image_url (gambar hanya lewat /items/{id}/image)."""
import pathlib, re

SRC = (pathlib.Path(__file__).resolve().parents[2] / "app/routers/items.py").read_text()


def test_put_tak_memetakan_image_url():
    blok = SRC.split("field_mappings = {", 1)[1].split("}", 1)[0]
    assert '"image_url"' not in blok


def test_post_tak_meneruskan_body_image_url():
    assert "body.image_url" not in SRC
