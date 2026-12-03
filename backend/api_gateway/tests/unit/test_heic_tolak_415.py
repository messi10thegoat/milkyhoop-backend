"""HEIC di pembaca dokumen (chat/OCR): tolak ramah, jangan diiklankan (3 Des 2026).

pillow-heif tak ada di image prod; vendor vision menolak byte HEIC mentah. Lampiran
(simpan/unduh) tetap menerima HEIC -- tes lain (test_attachment_limits, lampiran_*).
"""
import asyncio
import io
import os

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient
from starlette.datastructures import Headers

from app.attachment_limits import PESAN_HEIC_TOLAK, adalah_heic, enforce_attachment_limits
from app.services import chat_document_bridge as bridge
from app.services import document_intake as di


def _uf(nama, tipe, isi=b"x"):
    return UploadFile(file=io.BytesIO(isi), filename=nama, headers=Headers({"content-type": tipe}))


def test_pesan_menyebut_format_yang_didukung():
    for k in ("PDF", "JPG", "PNG", "WebP"):
        assert k in PESAN_HEIC_TOLAK


def test_adalah_heic_ekstensi_atau_tipe():
    assert adalah_heic("Foto.HEIC", "") and adalah_heic("a.heif", None)
    assert adalah_heic("a.jpg", "image/heic")  # klien menyamar via ekstensi
    assert not adalah_heic("a.jpg", "image/jpeg") and not adalah_heic(None, None)


def test_pesan_galat_lampiran_tak_lagi_mengiklankan_heic():
    from app.attachment_limits import PESAN_GALAT_LAMPIRAN
    assert "HEIC" not in PESAN_GALAT_LAMPIRAN["tipe_ditolak"]
    try:
        enforce_attachment_limits(10, "application/zip")
    except HTTPException as e:
        assert "HEIC" not in e.detail
    else:
        raise AssertionError("harus menolak zip")


def test_chat_validasi_menolak_heic_ramah():
    from app.routers import unified_chat as U
    for nama, tipe in (("a.heic", "image/heic"), ("a.heif", "application/octet-stream"),
                       ("a.jpg", "image/heic")):
        err = asyncio.run(U._validate_upload_files([_uf(nama, tipe)]))
        assert err and PESAN_HEIC_TOLAK in err[0], (nama, err)
    assert asyncio.run(U._validate_upload_files([_uf("a.png", "image/png")])) == []
    assert ".heic" not in U.UPLOAD_ALLOWED_EXTENSIONS and ".heic" not in U.IMAGE_EXTENSIONS


def test_jembatan_dokumen_tak_memuat_heic():
    assert not {".heic", ".heif"} & bridge.IMAGE_EXTENSIONS
    assert not {"image/heic", "image/heif"} & bridge.PIPELINE_MIME_TYPES
    assert not {"image/heic", "image/heif"} & set(di.ALLOWED_MIME_TYPES)


def test_intake_service_menolak_heic_sebelum_menyentuh_db():
    svc = di.DocumentIntakeService(pool=None)  # pool=None: menyentuh DB = AttributeError
    for nama, tipe in (("a.heic", "image/heic"), ("a.jpg", "image/heif")):
        try:
            asyncio.run(svc.upload_documents("t", "00000000-0000-0000-0000-000000000001", [_uf(nama, tipe)]))
        except di.TipeBerkasDitolak as e:
            assert str(e) == PESAN_HEIC_TOLAK
        else:
            raise AssertionError("harus ditolak")


def test_rute_intake_415_ramah_dan_jpeg_tak_kena(monkeypatch):
    from app.routers import document_intake as R

    async def _svc():
        return di.DocumentIntakeService(pool=None)  # menyentuh DB -> AttributeError -> 500

    async def _anggota(request):
        return None

    monkeypatch.setattr(R, "_get_service", _svc)
    monkeypatch.setattr(R, "_require_active_member", _anggota)
    monkeypatch.setattr(R, "get_user_context", lambda request: {"tenant_id": "t", "user_id": "00000000-0000-0000-0000-000000000001"})
    app = FastAPI()
    app.include_router(R.router)
    c = TestClient(app, raise_server_exceptions=False)
    r = c.post("/upload", files=[("files", ("a.heic", b"x", "image/heic"))])
    assert r.status_code == 415 and r.json()["detail"] == PESAN_HEIC_TOLAK, r.text
    # JPEG lolos validasi tipe (gagal belakangan di DB tiruan = 500, BUKAN 415/400)
    r = c.post("/upload", files=[("files", ("a.jpg", b"x", "image/jpeg"))])
    assert r.status_code == 500, r.text
    # tipe lain tetap 400 seperti dulu
    r = c.post("/upload", files=[("files", ("a.zip", b"x", "application/zip"))])
    assert r.status_code == 400, r.text
