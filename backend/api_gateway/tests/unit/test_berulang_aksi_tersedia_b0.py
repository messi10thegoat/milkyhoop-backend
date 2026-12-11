"""B0 (BE5, 10 Des): GET /api/bank-recurring per baris status_text + aksi_tersedia{pause,resume,stop,skip,generate}{tersedia,alasan}.
Aditif, murni dari baris (tanpa kueri/migrasi/uang). Penentu HARUS sama dengan pagar rute: diuji lawan _status/eksekusi nyata + kontrol merah."""
import asyncio
from datetime import date

import pytest
from pydantic import ValidationError

from app.routers import bank_recurring as BR
from app.services import kasbank_berulang as KB

TGL = date(2026, 1, 31)
AKSI = ("pause", "resume", "stop", "skip", "generate", "hapus")  # hapus: FE2 #17 (penentu = DELETE, selalu tersedia)


def _b(status, **o):
    b = {"id": "i", "nama": "Sewa", "status": status, "next_date": TGL.isoformat(), "end_date": None}
    b.update(o)
    return b


@pytest.mark.parametrize("status,tersedia", [
    ("active", {"pause", "stop", "skip", "generate", "hapus"}),
    ("paused", {"resume", "stop", "hapus"}),
    ("ended", {"hapus"}),
])
def test_matriks_aksi_per_status(status, tersedia):
    a = KB.aksi_tersedia(_b(status))
    assert set(a) == set(AKSI)
    assert {k for k, v in a.items() if v["tersedia"]} == tersedia
    for k, v in a.items():
        assert (v["alasan"] is None) == v["tersedia"], k   # alasan HANYA bila tak tersedia


def test_tanpa_tanggal_berikut_skip_generate_tak_tersedia():
    a = KB.aksi_tersedia(_b("active", next_date=None))
    assert not a["skip"]["tersedia"] and not a["generate"]["tersedia"] and a["pause"]["tersedia"]


def test_teks_status():
    assert KB.status_text(_b("active")) == "Aktif"
    assert KB.status_text(_b("paused")) == "Dijeda"
    assert KB.status_text(_b("ended")) == "Dihentikan"
    assert KB.status_text(_b("ended", end_date="2026-01-31", next_date="2026-02-28")) == "Berakhir"


def test_sama_dengan_pagar_rute_status():
    """Aksi pause/resume/stop tersedia <=> rute _status menerima status itu (dari-tuple sumber rute)."""
    import inspect
    src = inspect.getsource(BR)
    for fn, dari in (("jeda", '("active",)'), ("lanjut", '("paused",)'), ("hentikan", '("active", "paused")')):
        assert dari in src.split(f"async def {fn}")[1].split("@router")[0]
    assert 'if t["status"] != "active"' in src.split("async def lewati")[1].split("@router")[0]


def test_kontrak_bentuk_respons_lewat_response_model():
    baris = {"id": "i", "nama": "Sewa", "status": "active", "status_text": "Aktif", "payload": {"x": 1}, "amount": 5, "aksi_tersedia": KB.aksi_tersedia(_b("active"))}
    m = BR.DaftarBerulang(data=[baris]).model_dump()
    assert set(m["data"][0]["aksi_tersedia"]) == set(AKSI)
    assert m["data"][0]["payload"] == {"x": 1} and m["data"][0]["amount"] == 5   # medan lama tak terbuang (extra=allow)
    assert set(m["data"][0]["aksi_tersedia"]["pause"]) == {"tersedia", "alasan"}


def test_kontrol_merah_model_menolak_baris_tanpa_aksi():
    """Alat ukur bisa GAGAL: baris tanpa aksi_tersedia/status_text ditolak model."""
    with pytest.raises(ValidationError):
        BR.DaftarBerulang(data=[{"id": "i", "nama": "n", "status": "active"}])
    bad = KB.aksi_tersedia(_b("active")); bad.pop("skip")
    with pytest.raises(ValidationError):
        BR.DaftarBerulang(data=[{"id": "i", "nama": "n", "status": "active", "status_text": "Aktif", "aksi_tersedia": bad}])


def test_perkaya_menambah_medan():
    class C:
        async def fetch(self, sql, *a):
            return [{"id": __import__("uuid").uuid4(), "account_name": "BCA"}] if sql == KB.SQL_NAMA_BANK else []
    import uuid
    ba = str(uuid.uuid4())
    b = {"id": "i", "nama": "n", "bank_account_id": ba, "payload": {"direction": "out", "amount": 100}, "frequency": "monthly", "interval_count": 1,
         "next_date": "2026-01-31", "end_date": None, "status": "paused"}
    out = asyncio.run(KB.perkaya(C(), "t", [b]))[0]
    assert out["status_text"] == "Dijeda" and out["aksi_tersedia"]["resume"]["tersedia"]
