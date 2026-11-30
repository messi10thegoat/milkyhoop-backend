"""Paket pembelian Milkybook (putusan pemilik LANGSUNG 30 Nov 2026; kontrak + koreksi MASTER 30 Nov). Nol HTTP/LLM/DB."""
import asyncio
import json

import pytest

from app.milkybook.inti import aliran
from app.milkybook.inti import lampiran as L
from app.milkybook.inti.audit import AuditMemori
from app.milkybook.inti.kartu import StatusKartu, hash_payload
from app.milkybook.inti.pelaksana import JawabanBE
from app.milkybook.inti.penyimpanan import sesi_dari_dict, sesi_ke_dict
from app.milkybook.inti.putaran import Putaran, Sesi
from app.milkybook.inti.registri import Registri
from app.milkybook.inti.router import izin_berfitur
from app.milkybook.paket import pembelian as PB
from app.milkybook.paket import semua

from .conftest import BEPalsu, ModelPalsu, izin_semua, panggil, teks

VID, PID, BID = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222", "33333333-3333-4333-8333-333333333333"
PDF = b"%PDF-1.7\n" + b"x" * 100

DRAF = {"vendor_id": VID, "ref_no": "INV-77", "issue_date": "2026-11-30", "due_date": "2026-12-30", "status": "draft",
        "items": [{"product_id": PID, "product_name": "kaos polos", "qty": 10, "unit": "pcs", "price": 25000}]}

HITUNG = {"success": True, "calculation": {}, "data": {"ok": True, "blocks": [], "subtotal": 250000.0, "discount_amount": 0.0,
          "tax_amount": 0.0, "total_amount": 250000.0, "grand_total": 250000.0,
          "items": [{"line_number": 1, "product_name": "kaos polos", "qty": 10.0, "price": 25000.0, "subtotal": 250000.0, "total": 250000.0}]}}


class BEBerkas(BEPalsu):
    def __init__(self, rute=None, status_lampiran=201):
        super().__init__(rute)
        self.berkas = []
        self.status_lampiran = status_lampiran

    async def kirim_berkas(self, jalur, nama, jenis, isi):
        self.berkas.append({"jalur": jalur, "nama": nama, "jenis": jenis, "ukuran": len(isi)})
        self.panggilan.append({"metode": "POST", "jalur": jalur, "query": None, "badan": None, "header": {}})
        return JawabanBE(self.status_lampiran, {"success": self.status_lampiran < 400})


def be_beli(**kw):
    return BEBerkas({
        ("POST", "/api/bills/calculate"): JawabanBE(200, HITUNG),
        ("GET", f"/api/vendors/{VID}"): JawabanBE(200, {"success": True, "data": {"id": VID, "name": "CV Benang Jaya", "code": "V-001"}}),
        ("GET", f"/api/items/{PID}"): JawabanBE(200, {"success": True, "data": {"id": PID, "name": "Kaos Polos Hitam", "item_code": "KP-01"}}),
        ("POST", "/api/bills/v2"): JawabanBE(201, {"success": True, "message": "ok", "data": {"id": BID, "invoice_number": "PB-2611-0001", "status": "draft"}}),
    }, **kw)


def _putaran(naskah, gudang=None):
    p = Putaran(Registri(semua()), ModelPalsu(naskah), AuditMemori())
    p.gudang = gudang
    return p


async def _giliran(p, s, be, teks_="catat", **kw):
    a = aliran.Aliran()
    tok = aliran.pasang(a)
    try:
        return await p.giliran(s, teks_, be, izin_semua, **kw)
    finally:
        aliran.lepas(tok)


async def _setujui(p, s, kid, be):
    a = aliran.Aliran()
    tok = aliran.pasang(a)
    try:
        return await p.setujui(s, kid, be, izin_semua)
    finally:
        aliran.lepas(tok)


# ---------------------------------------------------------------- penjaga paket
def test_hanya_draf_status_posted_ditolak():
    assert PB.periksa_payload(DRAF) is None
    assert "draft" in PB.periksa_payload({**DRAF, "status": "posted"})  # kontrol merah: posting
    assert PB.periksa_payload({**DRAF, "vendor_id": None, "vendor_name": "Baru"})  # auto-create vendor /bills/v2
    assert PB.periksa_payload({**DRAF, "items": [{**DRAF["items"][0], "product_id": None}]})


def test_skema_tanpa_vendor_name_dan_status_hanya_draft():
    props = PB.SKEMA_DRAF["properties"]
    assert "vendor_name" not in props and props["status"]["enum"] == ["draft"]
    assert set(PB.SKEMA_DRAF["required"]) >= {"vendor_id", "status", "items"}


def test_lampiran_ke_faktur_dari_respons_v2():
    assert PB.lampiran_ke_faktur({"success": True, "data": {"id": BID}}) == f"/api/bills/{BID}/attachments"
    assert PB.lampiran_ke_faktur({"data": {"id": "../x"}}) is None


# ---------------------------------------------------------------- kartu: Tinjau + Setuju
async def test_kartu_rincian_dicocokkan_dari_master_dan_payload_identik():
    be = be_beli()
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("Silakan tinjau.")])
    s = Sesi("s1", "kaos-biru-konveksi", "u1")
    ev = await _giliran(p, s, be)
    k = s.kartu_menunggu()
    assert k is not None and k.payload["status"] == "draft"
    d = k.dokumen
    assert d["vendor"] == {"nama": "CV Benang Jaya", "kode": "V-001"}
    assert d["baris"][0] == {"nama": "Kaos Polos Hitam", "kode": "KP-01", "qty": 10.0, "satuan": "pcs", "harga": 25000.0, "subtotal": 250000.0}
    assert d["total"] == 250000.0
    pratinjau = next(c for c in be.panggilan if c["jalur"] == "/api/bills/calculate")
    assert be.tulis() == [pratinjau]  # sebelum Setuju: nol tulis (calculate = baca)
    await _setujui(p, s, k.kartu_id, be)
    tulis = [c for c in be.panggilan if c["jalur"] == "/api/bills/v2"]
    assert len(tulis) == 1 and tulis[0]["badan"] == pratinjau["badan"]  # payload pratinjau == tulis (koreksi MASTER 2)
    assert hash_payload(json.loads(tulis[0]["badan"])) == k.payload_hash
    assert tulis[0]["header"]["X-Idempotency-Key"] == k.kunci
    assert not [c for c in be.panggilan if c["jalur"].endswith("/post") or "/post/" in c["jalur"]]  # kontrol merah: nol posting
    assert json.loads(tulis[0]["badan"])["status"] == "draft"


async def test_model_mengubah_status_ke_posted_tanpa_kartu():
    be = be_beli()
    p = _putaran([panggil(("buat_faktur_pembelian_draf", {**DRAF, "status": "posted"})), teks("x")])
    s = Sesi("s1", "kaos-biru-konveksi", "u1")
    await _giliran(p, s, be)
    assert s.kartu_menunggu() is None
    assert not [c for c in be.panggilan if c["jalur"] in ("/api/bills/calculate", "/api/bills/v2")]


@pytest.mark.parametrize("rute", [f"/api/vendors/{VID}", f"/api/items/{PID}"])
async def test_vendor_atau_barang_tak_terbaca_tanpa_kartu(rute):
    be = be_beli()
    be.rute[("GET", rute)] = JawabanBE(404, {"detail": "Tidak ditemukan"})
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("x")])
    s = Sesi("s1", "kaos-biru-konveksi", "u1")
    await _giliran(p, s, be)
    assert s.kartu_menunggu() is None and not be.tulis()[1:]


async def test_buat_vendor_kartu_sendiri_lewat_pratinjau_vendor():
    be = be_beli()
    be.rute[("POST", "/api/vendors/preview")] = JawabanBE(200, {"success": True, "data": {"ok": True, "blocks": [], "payload": {}}})
    p = _putaran([panggil(("buat_vendor", {"name": "CV Benang Jaya", "vendor_type": "BADAN"})), teks("x")])
    s = Sesi("s1", "kaos-biru-konveksi", "u1")
    await _giliran(p, s, be)
    k = s.kartu_menunggu()
    assert k.tool == "buat_vendor" and k.jalur == "/api/vendors" and k.judul == "Buat vendor"


# ---------------------------------------------------------------- lampiran
def test_tipe_dari_tanda_tangan_byte():
    assert L.periksa_berkas([("a.pdf", PDF)])[0]["jenis"] == "application/pdf"
    with pytest.raises(L.GalatLampiran) as e:
        L.periksa_berkas([("nota.pdf", b"MZ\x90\x00 bukan pdf")])  # exe berganti nama
    assert e.value.status == 415
    with pytest.raises(L.GalatLampiran) as e:
        L.periksa_berkas([("besar.pdf", b"%PDF-" + b"0" * L.MAKS_BYTE)])
    assert e.value.status == 413
    with pytest.raises(L.GalatLampiran) as e:
        L.periksa_berkas([("a.pdf", PDF)] * 4)
    assert e.value.status == 422


async def test_blok_berkas_tak_tersimpan_dan_tak_dikirim_ulang():
    gudang = L.GudangMemori()
    p = _putaran([teks("Saya baca notanya."), teks("ok")], gudang)
    s = Sesi("s1", "kaos-biru-konveksi", "u1")
    daftar = L.periksa_berkas([("nota.pdf", PDF)])
    meta = await L.simpan_ke_sesi(gudang, s, daftar)
    await _giliran(p, s, BEBerkas(), blok_berkas=[L.blok_model(d) for d in daftar], penanda_berkas=L.penanda(meta))
    pertama = p.pemanggil.permintaan[0]["messages"]
    assert any(isinstance(m["content"], list) and any(b.get("type") == "document" for b in m["content"]) for m in pertama)
    disimpan = json.dumps(sesi_ke_dict(s))
    assert "document" not in disimpan and "base64" not in disimpan and "JVBERi" not in disimpan  # JVBERi = base64 "%PDF"
    await _giliran(p, sesi_dari_dict(json.loads(disimpan)), BEBerkas(), "lanjut")
    kedua = json.dumps(p.pemanggil.permintaan[1]["messages"])
    assert "JVBERi" not in kedua and '"document"' not in kedua and "nota.pdf" in kedua  # hanya penanda


async def test_giliran_dibatalkan_tetap_membuang_blok():
    class Lambat:
        dibatalkan = False

        async def __call__(self, **kw):
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                Lambat.dibatalkan = True
                raise
    p = Putaran(Registri(semua()), Lambat(), AuditMemori())
    s = Sesi("s1", "kaos-biru-konveksi", "u1")
    blok = [L.blok_model(L.periksa_berkas([("nota.pdf", PDF)])[0])]
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(_giliran(p, s, BEBerkas(), blok_berkas=blok, penanda_berkas="[penanda]"), 0.05)
    assert "JVBERi" not in json.dumps(s.messages)
    assert Lambat.dibatalkan  # panggilan model DIBATALKAN, bukan hanya respons diputus (koreksi MASTER 4)


async def test_lampiran_dipasang_sesudah_setuju_lalu_staging_dihapus():
    gudang = L.GudangMemori()
    be = be_beli()
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("tinjau"), teks("tersimpan")], gudang)
    s = Sesi("s1", "kaos-biru-konveksi", "u1")
    await L.simpan_ke_sesi(gudang, s, L.periksa_berkas([("nota.pdf", PDF)]))
    await _giliran(p, s, be)
    k = s.kartu_menunggu()
    assert k.lampiran == [s.lampiran[0]["id"]] and "lampiran" not in k.payload
    ev = await _setujui(p, s, k.kartu_id, be)
    assert be.berkas == [{"jalur": f"/api/bills/{BID}/attachments", "nama": "nota.pdf", "jenis": "application/pdf", "ukuran": len(PDF)}]
    assert s.lampiran[0]["status"] == "terpasang" and gudang.isi == {}
    assert next(e for e in ev if e["jenis"] == "lampiran")["berkas"][0]["ok"] is True


async def test_lampiran_gagal_faktur_tetap_draf_dan_pesan_jujur():
    gudang = L.GudangMemori()
    be = be_beli(status_lampiran=500)
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("tinjau"), teks("x")], gudang)
    s = Sesi("s1", "kaos-biru-konveksi", "u1")
    await L.simpan_ke_sesi(gudang, s, L.periksa_berkas([("nota.pdf", PDF)]))
    await _giliran(p, s, be)
    k = s.kartu_menunggu()
    ev = await _setujui(p, s, k.kartu_id, be)
    assert s.kartu[k.kartu_id].status == StatusKartu.SELESAI  # bukan rollback faktur
    e = next(e for e in ev if e["jenis"] == "lampiran")
    assert "unggah ulang" in e["pesan"] and s.lampiran[0]["status"] == "gagal"
    assert len(gudang.isi) == 1  # staging dipertahankan untuk coba ulang


# ---------------------------------------------------------------- flag
async def test_flag_absen_rute_tulis_pembelian_tak_diizinkan():
    mati = izin_berfitur(izin_semua, set())
    hasil = await mati(["/api/bills/v2", "/api/sales-orders"], "POST")
    assert hasil == {"/api/bills/v2": False, "/api/sales-orders": True}
    nyala = izin_berfitur(izin_semua, {PB.FLAG})
    assert (await nyala(["/api/bills/v2"], "POST")) == {"/api/bills/v2": True}
    tools_mati = {t.nama for t in await Registri(semua()).tools_untuk(mati)}
    assert "buat_faktur_pembelian_draf" not in tools_mati and "buat_vendor" not in tools_mati and "cari_vendor" in tools_mati
