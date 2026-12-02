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
        ("GET", "/api/bills"): JawabanBE(200, {"items": [], "total": 0, "has_more": False}),   # BUG-492/493: pagar nota ganda membaca daftar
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
    s.jenis_dokumen = "nota_pembelian_barang"  # Tahap 2 BUG-492: dokumen sudah dipilah (jalur nota sah)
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
    s.jenis_dokumen = "nota_pembelian_barang"  # Tahap 2 BUG-492: dokumen sudah dipilah (jalur nota sah)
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
    reg = Registri(semua())
    tools_mati = {t.nama for t in await reg.tools_untuk(mati)}
    tools_nyala = {t.nama for t in await reg.tools_untuk(nyala)}
    nama_beli = {t.nama for t in PB.TOOLS}
    # paket mati (plug-in, gold reference 1 Des): SEMUA tool paket tak terlihat (dulu READ cari_vendor tetap tampil)
    assert not (nama_beli & tools_mati) and {"cari_vendor", "buat_faktur_pembelian_draf", "buat_vendor"} <= tools_nyala
    assert "buat_penawaran" in tools_mati                                            # paket tanpa flag tetap aktif


def test_pengetahuan_paket_mati_tak_dimuat_ke_prompt():
    reg = Registri(semua())
    pb = next(p for p in reg.paket if p.modul == "pembelian")
    kalimat = pb.pengetahuan.splitlines()[0]
    assert kalimat not in reg.pengetahuan(set()) and kalimat in reg.pengetahuan({PB.FLAG})
    p = _putaran([])
    s_mati, _, h_mati = p._system_untuk(set())
    s_nyala, _, h_nyala = p._system_untuk({PB.FLAG})
    assert kalimat not in s_mati[0]["text"] and kalimat in s_nyala[0]["text"] and h_mati != h_nyala


def test_paket_pembelian_plugin_dan_inti_tanpa_impor_pembelian():
    reg = Registri(semua())
    assert reg.penerima_berkas(set()) is None and reg.penerima_berkas({PB.FLAG}).modul == "pembelian"
    pb = reg.penerima_berkas({PB.FLAG})
    assert pb.flag == PB.FLAG and pb.izin_modul == ("purchase_invoice", "C") and pb.terima_berkas["aksi"]["id"] == "fbeli"
    import pathlib
    inti = pathlib.Path(__file__).resolve().parents[2] / "app" / "milkybook" / "inti"
    for f in inti.glob("*.py"):
        isi = f.read_text(encoding="utf-8")
        assert "paket import pembelian" not in isi and "paket.pembelian" not in isi, f.name    # metrik: inti/ tak tahu modul


# ---------------------------------------------------------------- BUG-489: lampiran milik SATU kartu
PDF2 = b"%PDF-1.7\n" + b"y" * 120


async def _sesi_dua_berkas(gudang):
    s = Sesi("s2", "kaos-biru-konveksi", "u1")
    await L.simpan_ke_sesi(gudang, s, L.periksa_berkas([("nota-a.pdf", PDF), ("nota-b.pdf", PDF2)]))
    s.jenis_dokumen = "nota_pembelian_barang"  # Tahap 2 BUG-492: dokumen sudah dipilah (jalur nota sah)
    return s


async def test_bug489_dua_nota_dua_faktur_lampiran_tak_tertukar():
    gudang = L.GudangMemori()
    be = be_beli()
    s = await _sesi_dua_berkas(gudang)
    ida, idb = s.lampiran[0]["id"], s.lampiran[1]["id"]
    p = _putaran([panggil(("buat_faktur_pembelian_draf", {**DRAF, "lampiran_ids": [ida]})), teks("tinjau a"), teks("a tersimpan"),
                  panggil(("buat_faktur_pembelian_draf", {**DRAF, "ref_no": "INV-78", "lampiran_ids": [idb]})), teks("tinjau b"), teks("b tersimpan")],
                 gudang)
    await _giliran(p, s, be)
    ka = s.kartu_menunggu()
    assert ka.lampiran == [ida] and "lampiran_ids" not in ka.payload
    await _setujui(p, s, ka.kartu_id, be)
    await _giliran(p, s, be, "lanjut nota b")
    kb = s.kartu_menunggu()
    assert kb.lampiran == [idb]
    await _setujui(p, s, kb.kartu_id, be)
    assert [b["nama"] for b in be.berkas] == ["nota-a.pdf", "nota-b.pdf"]          # tiap faktur SATU nota miliknya
    badan = [c["badan"] for c in be.panggilan if c["jalur"] in ("/api/bills/calculate", "/api/bills/v2")]
    assert badan and all(b"lampiran_ids" not in (b if isinstance(b, bytes) else json.dumps(b or {}).encode()) for b in badan)              # lampiran_ids tak pernah dikirim ke BE uang


async def test_bug489_beberapa_berkas_tanpa_lampiran_ids_ditolak():
    gudang = L.GudangMemori()
    be = be_beli()
    s = await _sesi_dua_berkas(gudang)
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("maaf")], gudang)
    await _giliran(p, s, be)
    assert s.kartu_menunggu() is None
    assert not [c for c in be.panggilan if c["jalur"] == "/api/bills/calculate"]


async def test_bug489_id_asing_atau_sudah_diklaim_ditolak():
    gudang = L.GudangMemori()
    be = be_beli()
    s = await _sesi_dua_berkas(gudang)
    ida = s.lampiran[0]["id"]
    p = _putaran([panggil(("buat_faktur_pembelian_draf", {**DRAF, "lampiran_ids": ["bukan-id"]})), teks("maaf"),
                  panggil(("buat_faktur_pembelian_draf", {**DRAF, "lampiran_ids": [ida]})), teks("tinjau"),
                  panggil(("buat_faktur_pembelian_draf", {**DRAF, "ref_no": "X", "lampiran_ids": [ida]})), teks("maaf2")], gudang)
    await _giliran(p, s, be)
    assert s.kartu_menunggu() is None                                                 # id asing
    await _giliran(p, s, be, "pakai a")
    k1 = s.kartu_menunggu()
    assert k1.lampiran == [ida]
    await _setujui(p, s, k1.kartu_id, be)
    await _giliran(p, s, be, "lagi a")
    assert s.kartu_menunggu() is None                                                 # id a sudah diklaim faktur pertama


def test_label_id_tetap_teks_dan_penanda_memuat_id():
    m = {"id": "abc123", "nama": "nota.pdf", "jenis": "application/pdf", "ukuran": 9}
    assert L.label_id(m) == {"type": "text", "text": "[lampiran_id: abc123 · nota.pdf]"}
    assert "lampiran_id abc123" in L.penanda([m])


# ---------------------------------------------------------------- BUG-490: audit jalur uang fail-closed + sidik lampiran + log galat model
class AuditRapuh(AuditMemori):
    async def tulis_wajib(self, baris):
        raise RuntimeError("db mati")


async def test_bug490_audit_wajib_gagal_nol_tulisan_kartu_tetap_menunggu():
    gudang = L.GudangMemori()
    be = be_beli()
    p = Putaran(Registri(semua()), ModelPalsu([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("tinjau")]), AuditRapuh())
    p.gudang = gudang
    s = Sesi("s9", "kaos-biru-konveksi", "u1")
    await L.simpan_ke_sesi(gudang, s, L.periksa_berkas([("nota.pdf", PDF)]))
    s.jenis_dokumen = "nota_pembelian_barang"  # Tahap 2 BUG-492: dokumen sudah dipilah (jalur nota sah)
    await _giliran(p, s, be)
    k = s.kartu_menunggu()
    ev = await _setujui(p, s, k.kartu_id, be)
    assert ev[0]["kode"] == "audit_gagal" and k.status == StatusKartu.MENUNGGU
    assert not [c for c in be.panggilan if c["jalur"] == "/api/bills/v2"] and be.berkas == []


async def test_bug490_sidik_lampiran_tercatat_dan_disetujui_sebelum_tulis():
    gudang = L.GudangMemori()
    be = be_beli()
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("tinjau"), teks("ok")], gudang)
    s = Sesi("s10", "kaos-biru-konveksi", "u1")
    await L.simpan_ke_sesi(gudang, s, L.periksa_berkas([("nota.pdf", PDF)]))
    s.jenis_dokumen = "nota_pembelian_barang"  # Tahap 2 BUG-492: dokumen sudah dipilah (jalur nota sah)
    await _giliran(p, s, be)
    await _setujui(p, s, s.kartu_menunggu().kartu_id, be)
    st = [b for b in p.audit.baris if b.peristiwa == "kartu_setuju"]
    assert [b.hasil for b in st][:1] == ["pra_tulis"] and st[0].status_be is None          # pra-tulis SEBELUM tulis
    assert len(st) == 2 and st[1].hasil != "pra_tulis" and st[1].status_be is not None     # pasca-tulis
    lb = [b for b in p.audit.baris if b.peristiwa == "tool" and (b.hasil or "").startswith("lampiran_berkas:")]
    assert len(lb) == 1 and lb[0].payload_hash == s.lampiran[0]["sha256"] and lb[0].hasil.startswith("lampiran_berkas:ok:")


async def test_galat_model_ditulis_ke_log(caplog):
    from app.milkybook.inti.model import GalatModel

    def gagal(messages):
        raise GalatModel("lain", "AuthenticationError 401")
    p = Putaran(Registri(semua()), ModelPalsu([gagal]), AuditMemori())
    s = Sesi("s11", "kaos-biru-konveksi", "u1")
    import logging
    with caplog.at_level(logging.WARNING, logger="app.milkybook.inti.putaran"):
        ev = await _giliran(p, s, be_beli())
    assert any(e.get("kode") == "model_lain" for e in ev)
    assert any("galat model sesi=s11" in r.getMessage() and "AuthenticationError 401" in r.getMessage() for r in caplog.records)


# ---------------------------------------------------------------- BUG-491: duplikat nomor faktur vendor = PERINGATAN (ikut Accurate)
def _be_daftar(isi, status=200):
    be = be_beli()
    be.rute[("GET", "/api/bills")] = JawabanBE(status, isi)
    return be


async def _kartu_dengan(be):
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("tinjau")])
    s = Sesi("s12", "kaos-biru-konveksi", "u1")
    await _giliran(p, s, be)
    return s.kartu_menunggu()


async def test_bug491_ref_vendor_sama_peringatan_tinggi_kartu_tetap_lahir():
    be = _be_daftar({"items": [{"id": "b0", "invoice_number": "PI-2611-0001", "ref_no": " inv-77 ", "status": "draft"}]})
    k = await _kartu_dengan(be)
    assert k is not None
    pr = k.dokumen["peringatan"]
    assert len(pr) == 1 and pr[0]["kode"] == "DUPLIKAT_REF_VENDOR" and pr[0]["tingkat"] == "tinggi" and "PI-2611-0001" in pr[0]["pesan"]
    q = next(c for c in be.panggilan if c["jalur"] == "/api/bills")["query"]
    assert q["vendor_id"] == VID and q["search"] == "INV-77"


async def test_bug491_batal_atau_ref_mirip_atau_tanpa_izin_tanpa_peringatan():
    for isi, st in [({"items": [{"invoice_number": "PI-1", "ref_no": "INV-77", "status": "void"}]}, 200),
                    ({"items": [{"invoice_number": "PI-2", "ref_no": "INV-770", "status": "draft"}]}, 200),
                    ({"detail": "Forbidden"}, 403)]:
        k = await _kartu_dengan(_be_daftar(isi, st))
        assert k is not None and k.dokumen["peringatan"] == []


# ---------------------------------------------------------------- R1: amplop dokumen-kartu/1 (teks dari server, aditif)
def test_format_tampil_server():
    from app.milkybook.inti import format_tampil as F
    assert F.rupiah(1209999.75) == "Rp 1.210.000" and F.rupiah(1092499.4) == "Rp 1.092.499" and F.rupiah("2500") == "Rp 2.500"
    assert F.rupiah(0.5) == "Rp 1" and F.rupiah(-1500) == "-Rp 1.500" and F.rupiah(None) is None and F.rupiah("x") is None
    assert F.qty(12.5) == "12,5" and F.qty(1000) == "1.000" and F.qty("3.00") == "3" and F.qty(0.12345) == "0,1235"
    assert F.tanggal("2026-11-28") == "28 Nov 2026" and F.tanggal("besok") is None
    assert F.nilai_teks(None, "uang") == {"nilai": None, "teks": "—"}


async def test_amplop_dokumen_kartu_di_kartu_dan_pulih_dari_simpanan():
    gudang = L.GudangMemori()
    be = _be_daftar({"items": [{"invoice_number": "PI-9", "ref_no": "INV-77", "status": "draft"}]})
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("tinjau")], gudang)
    s = Sesi("s13", "kaos-biru-konveksi", "u1")
    await L.simpan_ke_sesi(gudang, s, L.periksa_berkas([("nota.pdf", PDF)]))
    s.jenis_dokumen = "nota_pembelian_barang"  # Tahap 2 BUG-492: dokumen sudah dipilah (jalur nota sah)
    ev = await _giliran(p, s, be)
    k = s.kartu_menunggu()
    a = k.dokumen_kartu
    assert a["skema"] == "dokumen-kartu/1" and a["pihak"] == {"label": "Vendor", "nama": "CV Benang Jaya", "kode": "V-001"}
    assert [c["kunci"] for c in a["kolom"]] == ["barang", "qty", "harga", "subtotal"]
    assert a["baris"][0]["qty"] == {"nilai": 10.0, "teks": "10 pcs"} and a["baris"][0]["harga"]["teks"] == "Rp 25.000"
    assert a["total"] == {"nilai": 250000.0, "teks": "Rp 250.000"} and a["lampiran"] == {"jumlah": 1}
    assert a["tanggal"] == [{"label": "Tanggal", "teks": "30 Nov 2026"}, {"label": "Jatuh tempo", "teks": "30 Des 2026"}]
    assert a["peringatan"][0]["kode"] == "DUPLIKAT_REF_VENDOR" and a["peringatan"][0]["tingkat"] == "tinggi"
    kartu_ev = next(e for e in ev if e["jenis"] == "kartu")
    assert kartu_ev["dokumen_kartu"] == a and kartu_ev["dokumen"]["vendor"]["nama"] == "CV Benang Jaya"   # aditif: lama tetap ada
    s2 = sesi_dari_dict(sesi_ke_dict(s))
    assert s2.kartu[k.kartu_id].dokumen_kartu == a


async def test_tool_tanpa_amplop_kartu_tanpa_medan_dokumen_kartu():
    be = be_beli()
    be.rute[("POST", "/api/vendors/preview")] = JawabanBE(200, {"success": True, "data": {"ok": True, "blocks": [], "rencana": "baru", "payload": {}}})
    p = _putaran([panggil(("buat_vendor", {"name": "CV Baru"})), teks("tinjau")])
    s = Sesi("s14", "kaos-biru-konveksi", "u1")
    ev = await _giliran(p, s, be)
    kartu_ev = next(e for e in ev if e["jenis"] == "kartu")
    assert "dokumen_kartu" not in kartu_ev



# ---------------------------------------------------------------- PROBE-MODEL (MASTER 1 Des): kunci tak pernah keluar
def test_cek_otentikasi_ok_dan_galat_tanpa_kunci():
    import asyncio
    from app.milkybook.inti.model import PemanggilAnthropic

    class _Daftar:
        def __init__(self, galat=None):
            self.galat = galat

        async def list(self, limit=1):
            if self.galat:
                raise self.galat

    class _Klien:
        def __init__(self, galat=None):
            self.models = _Daftar(galat)

    p = PemanggilAnthropic.__new__(PemanggilAnthropic)
    p._client = _Klien()
    assert asyncio.run(p.cek_otentikasi()) == "ok"
    import anthropic
    import httpx
    galat = anthropic.AuthenticationError("invalid x-api-key sk-ant-RAHASIA", response=httpx.Response(401, request=httpx.Request("GET", "https://x")), body=None)
    p._client = _Klien(galat)
    hasil = asyncio.run(p.cek_otentikasi())
    assert hasil.startswith("galat:") and "401" in hasil and "sk-ant" not in hasil and "RAHASIA" not in hasil



async def test_bug489_lampiran_kartu_gagal_tetap_diklaim_tak_diambil_faktur_baru():
    """Kartu GAGAL (tulis tak pasti, 5xx berulang): lampirannya tetap staging tapi MILIK kartu itu -> faktur baru tak boleh mengambilnya."""
    gudang = L.GudangMemori()
    be = be_beli()
    be.rute[("POST", "/api/bills/v2")] = JawabanBE(503, {"detail": "sibuk"})
    s = Sesi("s15", "kaos-biru-konveksi", "u1")
    await L.simpan_ke_sesi(gudang, s, L.periksa_berkas([("nota.pdf", PDF)]))
    s.jenis_dokumen = "nota_pembelian_barang"  # Tahap 2 BUG-492: dokumen sudah dipilah (jalur nota sah)
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("tinjau"), teks("gagal"),
                  panggil(("buat_faktur_pembelian_draf", {**DRAF, "ref_no": "INV-99"})), teks("tinjau 2")], gudang)
    await _giliran(p, s, be)
    k1 = s.kartu_menunggu()
    await _setujui(p, s, k1.kartu_id, be)
    assert k1.status == StatusKartu.GAGAL and s.lampiran[0]["status"] == "staging"
    await _giliran(p, s, be, "faktur lain")
    k2 = s.kartu_menunggu()
    assert k2 is not None and k2.lampiran == []                                       # nota milik kartu GAGAL tak diambil


# BUG-498: lampiran gagal diam-diam di LIVE (gateway --workers 2: gudang hanya diisi rute pesan-dokumen).
def test_bug498_putaran_produksi_gudang_terpasang_sejak_dibangun(monkeypatch):
    from app.milkybook import pasang
    pasang._putaran.cache_clear()
    try:
        p = pasang._putaran()
        assert p.gudang is not None and type(p.gudang).__name__ == "GudangMinio"
    finally:
        pasang._putaran.cache_clear()


@pytest.mark.parametrize("gudang_ada,status,sebab", [(False, 201, "sebab=gudang_kosong"), (True, 500, "sebab=status=500")])
async def test_bug498_sebab_lampiran_gagal_tercatat_di_log(caplog, gudang_ada, status, sebab):
    gudang = L.GudangMemori()
    be = be_beli(status_lampiran=status)
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("tinjau"), teks("ok")], gudang)
    s = Sesi("s498", "kaos-biru-konveksi", "u1")
    await L.simpan_ke_sesi(gudang, s, L.periksa_berkas([("nota.pdf", PDF)]))
    s.jenis_dokumen = "nota_pembelian_barang"  # Tahap 2 BUG-492: dokumen sudah dipilah (jalur nota sah)
    await _giliran(p, s, be)
    if not gudang_ada:
        p.gudang = None  # Setuju ditangani worker yang gudangnya kosong
    with caplog.at_level("WARNING"):
        await _setujui(p, s, s.kartu_menunggu().kartu_id, be)
    baris = [r.getMessage() for r in caplog.records if "lampiran gagal" in r.getMessage()]
    assert len(baris) == 1 and sebab in baris[0] and "nota.pdf" not in baris[0]


async def test_bug498_dua_proses_unggah_di_A_setuju_di_B(monkeypatch):
    """Meniru gateway --workers 2: dua _putaran() produksi terpisah (lru_cache per proses) berbagi gudang (MinIO).
    Unggah + giliran lewat A, Setuju lewat B (B tak pernah melayani rute unggah) -> lampiran WAJIB terpasang."""
    from app.milkybook import pasang
    bersama = L.GudangMemori()
    monkeypatch.setattr(pasang, "_gudang", lambda: bersama)

    def proses(naskah):
        pasang._putaran.cache_clear()
        p = pasang._putaran()
        p.pemanggil, p.pemanggil_baca, p.audit = ModelPalsu(naskah), None, AuditMemori()
        from app.milkybook.inti.putaran import kunci_memori
        p.kunci_tulis = kunci_memori  # tanpa DB di tes; kunci Postgres diuji test_bug492_putaran_produksi_kunci_lintas_worker_postgres
        return p
    try:
        a = proses([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("tinjau")])
        b = proses([teks("ok")])
    finally:
        pasang._putaran.cache_clear()
    assert a is not b
    s = Sesi("s498b", "kaos-biru-konveksi", "u1")
    be = be_beli()
    await L.simpan_ke_sesi(bersama, s, L.periksa_berkas([("nota.pdf", PDF)]))
    s.jenis_dokumen = "nota_pembelian_barang"  # Tahap 2 BUG-492: dokumen sudah dipilah (jalur nota sah)
    await _giliran(a, s, be)
    await _setujui(b, s, s.kartu_menunggu().kartu_id, be)
    assert len(be.berkas) == 1 and be.berkas[0]["jalur"] == f"/api/bills/{BID}/attachments"
    assert [x.hasil for x in b.audit.baris if (x.hasil or "").startswith("lampiran:")] == ["lampiran:terpasang=1 gagal=0"]


# BUG-501: langkah 0 KENALI DOKUMEN (struk biaya/penjualan/KTP -> nol tool tulis) SEBELUM cari_vendor; dimuat ke prompt paket.
def test_bug501_pengetahuan_kenali_dokumen_sebelum_cari_vendor():
    t = PB.paket().pengetahuan
    i0, i_cari = t.find("0. KENALI DOKUMEN"), t.find("`cari_vendor` dengan nama vendor")
    assert 0 <= i0 < i_cari
    for kata in ("struk biaya", "menu Biaya", "JANGAN panggil tool tulis apa pun", "buat_vendor", "Jangan mengutip nominal"):
        assert kata in t
    assert "0. KENALI DOKUMEN" in Registri(semua()).pengetahuan(["milkybook_pembelian_v1"])



# ---------------------------------------------------------------- BUG-492/493: nota ganda = TOLAK di Setuju, NOL tulis (pemilik LANGSUNG 2 Des)
async def _setuju_dgn_daftar(isi, status=200, ref=None):
    be = _be_daftar({"items": []})
    k = await _kartu_dengan(be)
    if ref is not None:
        k.payload["ref_no"] = ref
    be.rute[("GET", "/api/bills")] = JawabanBE(status, isi)       # faktur sama dibuat di layar lain SESUDAH kartu lahir
    p = _putaran([teks("dijelaskan")])
    s = Sesi("s12", "kaos-biru-konveksi", "u1")
    s.kartu[k.kartu_id] = k
    ev = await _setujui(p, s, k.kartu_id, be)
    return p, k, be, ev


async def test_bug492_setuju_nota_ganda_diblok_nol_tulis_audit_dan_pesan():
    p, k, be, ev = await _setuju_dgn_daftar({"items": [{"id": "b0", "invoice_number": "PB-2612-0001", "ref_no": " inv-77 ", "status": "posted"}]})
    assert not [c for c in be.panggilan if c["jalur"] == "/api/bills/v2"]
    assert k.status == StatusKartu.BASI
    g = next(e for e in ev if e["jenis"] == "galat")
    assert g["kode"] == "DUPLIKAT_REF_VENDOR" and "PB-2612-0001" in g["pesan"] and "tidak dibuat" in g["pesan"]
    st = [b for b in p.audit.baris if b.peristiwa == "kartu_setuju"]
    assert [b.hasil for b in st] == ["pra_tulis", "diblok_pagar:DUPLIKAT_REF_VENDOR"] and st[1].status_be is None


@pytest.mark.parametrize("isi,status", [({"items": [{"invoice_number": "PB-1", "ref_no": "INV-77", "status": "void"}]}, 200),
                                        ({"items": [{"invoice_number": "PB-1", "ref_no": "INV-77", "status": "cancelled"}]}, 200),
                                        ({"items": [{"invoice_number": "PB-2", "ref_no": "INV-770", "status": "draft"}]}, 200),
                                        ({"items": []}, 200)])
async def test_bug492_batal_atau_ref_beda_lolos_menulis(isi, status):
    _p, k, be, _ev = await _setuju_dgn_daftar(isi, status)
    assert len([c for c in be.panggilan if c["jalur"] == "/api/bills/v2"]) == 1 and k.status == StatusKartu.SELESAI


async def test_bug492_draf_dihitung_dan_baca_gagal_fail_closed():
    _p, k, be, ev = await _setuju_dgn_daftar({"items": [{"invoice_number": "PB-3", "ref_no": "INV-77", "status": "draft"}]})
    assert not [c for c in be.panggilan if c["jalur"] == "/api/bills/v2"]
    _p, k, be, ev = await _setuju_dgn_daftar({"detail": "Forbidden"}, 403)
    assert not [c for c in be.panggilan if c["jalur"] == "/api/bills/v2"]
    assert next(e for e in ev if e["jenis"] == "galat")["kode"] == "duplikat_tak_terperiksa"


async def test_bug492_ref_kosong_tanpa_pagar_tetap_menulis():
    _p, k, be, _ev = await _setuju_dgn_daftar({"items": [{"invoice_number": "PB-4", "ref_no": "", "status": "draft"}]}, ref="")
    assert len([c for c in be.panggilan if c["jalur"] == "/api/bills/v2"]) == 1


async def test_bug492_balapan_dua_setuju_bersamaan_hanya_satu_menulis():
    """Dua sesi, nota SAMA, Setuju BERSAMAAN: GET daftar menyerah giliran (await) sebelum menjawab -> tanpa kunci keduanya lolos.
    Dengan kunci_tulis (tenant+vendor+ref) cek+tulis berurutan -> tepat SATU POST, yang kedua diblok."""
    tercatat = []
    fase = {"setuju": False, "n": 0}
    dua_tiba = asyncio.Event()

    async def daftar(**kw):
        potret = [dict(x) for x in tercatat]   # baca = keadaan SAAT permintaan tiba (seperti transaksi baca DB)
        if fase["setuju"]:  # penghalang: tanpa kunci kedua cek TUMPANG TINDIH (keduanya melihat daftar sebelum POST mana pun)
            fase["n"] += 1
            if fase["n"] >= 2:
                dua_tiba.set()
            try:
                await asyncio.wait_for(dua_tiba.wait(), 0.3)
            except asyncio.TimeoutError:
                pass  # dgn kunci: cek kedua baru tiba sesudah tulis pertama -> tak menunggu selamanya
        return JawabanBE(200, {"items": potret})

    class BEStatus(BEBerkas):
        async def kirim(self, metode, jalur, *, query=None, badan=None, header=None):
            if (metode, jalur) == ("GET", "/api/bills"):
                self.panggilan.append({"metode": metode, "jalur": jalur, "query": query, "badan": badan, "header": {}})
                return await daftar()
            j = await super().kirim(metode, jalur, query=query, badan=badan, header=header)
            if (metode, jalur) == ("POST", "/api/bills/v2") and j.status < 400:
                tercatat.append({"invoice_number": f"PB-{len(tercatat) + 1}", "ref_no": "INV-77", "status": "draft"})
            return j

    def be_s():
        b = BEStatus(be_beli().rute)
        return b
    sesi = []
    for i in range(2):
        b = be_s()
        tercatat_awal = list(tercatat)
        k = await _kartu_dengan(b)
        tercatat[:] = tercatat_awal
        s = Sesi(f"sb{i}", "kaos-biru-konveksi", "u1")
        s.kartu[k.kartu_id] = k
        sesi.append((s, k, b))
    p = _putaran([teks("a"), teks("b")])
    fase["setuju"] = True
    await asyncio.gather(*[_setujui(p, s, k.kartu_id, b) for s, k, b in sesi])
    posts = [c for _s, _k, b in sesi for c in b.panggilan if c["jalur"] == "/api/bills/v2"]
    assert len(posts) == 1 and len(tercatat) == 1
    assert sorted(k.status.value for _s, k, _b in sesi) == ["basi", "selesai"]


def test_bug492_putaran_produksi_kunci_lintas_worker_postgres():
    from app.milkybook import pasang
    pasang._putaran.cache_clear()
    try:
        assert pasang._putaran().kunci_tulis is pasang._kunci_pg
    finally:
        pasang._putaran.cache_clear()


def test_bug492_kunci_tulis_ternormalisasi():
    k = PB.kunci_tulis_faktur
    assert k({"vendor_id": VID, "ref_no": " inv-77 "}) == k({"vendor_id": VID, "ref_no": "INV-77"}) is not None
    assert k({"vendor_id": VID, "ref_no": ""}) is None and k({"vendor_id": VID, "ref_no": "INV-78"}) != k({"vendor_id": VID, "ref_no": "INV-77"})


def test_daftar_nomor_dan_n_lainnya():
    """Nit BUG-492/493: lebih dari 3 dokumen sama → 3 nomor + 'dan N lainnya' (dulu dipotong diam-diam)."""
    from app.milkybook.paket.pembelian import daftar_nomor
    b = lambda n: {"invoice_number": n}  # noqa: E731
    assert daftar_nomor([b("PB-1")]) == "PB-1"
    assert daftar_nomor([b("PB-1"), b("PB-2"), b("PB-3")]) == "PB-1, PB-2, PB-3"
    assert daftar_nomor([b("PB-1"), b("PB-2"), b("PB-3"), b("PB-4"), b("PB-5")]) == "PB-1, PB-2, PB-3 dan 2 lainnya"
    assert daftar_nomor([{"id": "x9"}]) == "x9"


# ---------------------------------------------------------------- Tahap 2 BUG-492/501: penjaga KODE jenis_dokumen (GO MASTER 2 Des)
async def _sesi_berkas_belum_dipilah(gudang):
    s = Sesi("sj", "kaos-biru-konveksi", "u1")
    await L.simpan_ke_sesi(gudang, s, L.periksa_berkas([("struk.pdf", PDF)]))
    return s


VENDOR_SPBU = {"name": "SPBU 34-123", "vendor_type": "BADAN"}


async def test_tahap2_u1_struk_biaya_buat_vendor_ditolak_nol_kartu():
    gudang = L.GudangMemori()
    be = be_beli()
    s = await _sesi_berkas_belum_dipilah(gudang)
    p = _putaran([panggil(("jenis_dokumen", {"jenis": "struk_biaya", "alasan": "struk BBM SPBU"}), ("buat_vendor", VENDOR_SPBU)),
                  teks("Ini struk biaya BBM, bukan nota pembelian barang.")], gudang)
    await _giliran(p, s, be)
    assert s.kartu_menunggu() is None and s.jenis_dokumen == "struk_biaya"
    assert not [c for c in be.panggilan if c["jalur"].startswith("/api/vendors")]          # nol pratinjau/tulis vendor
    tr = json.dumps(p.pemanggil.permintaan[1]["messages"][-1])
    assert "bukan dokumen untuk dicatat di sini" in tr
    assert any(b.hasil == "diblok_pagar:JENIS_DOKUMEN:struk_biaya" for b in p.audit.baris)


async def test_tahap2_u2_tanpa_jenis_dokumen_write_ditolak_lalu_ulang_di_giliran_sama():
    gudang = L.GudangMemori()
    be = be_beli()
    s = await _sesi_berkas_belum_dipilah(gudang)
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)),                                   # lupa memanggil
                  panggil(("jenis_dokumen", {"jenis": "nota_pembelian_barang", "alasan": "faktur vendor berisi barang"})),
                  panggil(("buat_faktur_pembelian_draf", DRAF)), teks("Silakan tinjau.")], gudang)
    await _giliran(p, s, be)
    tr = json.dumps(p.pemanggil.permintaan[1]["messages"][-1])
    assert "panggil jenis_dokumen dulu" in tr                                                    # penolakan menyuruh memanggil
    k = s.kartu_menunggu()
    assert k is not None and k.tool == "buat_faktur_pembelian_draf"                              # ulang di giliran SAMA berhasil
    assert any(b.hasil == "diblok_pagar:JENIS_DOKUMEN:belum" for b in p.audit.baris)


async def test_tahap2_u3_nota_pembelian_kartu_lahir():
    gudang = L.GudangMemori()
    be = be_beli()
    s = await _sesi_berkas_belum_dipilah(gudang)
    p = _putaran([panggil(("jenis_dokumen", {"jenis": "nota_pembelian_barang", "alasan": "nota vendor"}), ("buat_faktur_pembelian_draf", DRAF)),
                  teks("Silakan tinjau.")], gudang)
    await _giliran(p, s, be)
    assert s.kartu_menunggu() is not None


async def test_tahap2_u4_tanpa_berkas_penjaga_tak_berlaku_dan_tool_tak_ditawarkan():
    be = be_beli()
    p = _putaran([panggil(("buat_faktur_pembelian_draf", DRAF)), teks("Silakan tinjau.")])
    s = Sesi("s1", "kaos-biru-konveksi", "u1")
    await _giliran(p, s, be)
    assert s.kartu_menunggu() is not None                                                        # alur teks tanpa berkas utuh
    assert "jenis_dokumen" not in [t["name"] for t in p.pemanggil.permintaan[0]["tools"]]


async def test_tahap2_u5_unggahan_baru_mereset_jenis():
    gudang = L.GudangMemori()
    s = await _sesi_berkas_belum_dipilah(gudang)
    s.jenis_dokumen = "nota_pembelian_barang"
    daftar = L.periksa_berkas([("nota2.pdf", PDF2)])
    meta = await L.simpan_ke_sesi(gudang, s, daftar)
    p = _putaran([teks("Saya baca notanya.")], gudang)
    await _giliran(p, s, BEBerkas(), blok_berkas=[L.blok_model(d) for d in daftar], penanda_berkas=L.penanda(meta))
    assert s.jenis_dokumen is None
    assert "jenis_dokumen" in [t["name"] for t in p.pemanggil.permintaan[0]["tools"]]


def test_tahap2_u6_enum_jenis_dari_paket_dan_wajib_bagi_penerima_berkas():
    from app.milkybook.inti.putaran import tool_jenis_dokumen, JENIS_DOKUMEN_INTI
    from app.milkybook.inti.registri import Paket
    r = Registri(semua())
    assert r.jenis_berkas_semua() == ["nota_pembelian_barang"]
    enum = tool_jenis_dokumen(r.jenis_berkas_semua())["input_schema"]["properties"]["jenis"]["enum"]
    assert enum[0] == "nota_pembelian_barang" and set(JENIS_DOKUMEN_INTI) <= set(enum)
    with pytest.raises(ValueError):
        Paket("x", [], terima_berkas={"teks_bawaan": "x"})                                       # penerima berkas tanpa jenis_berkas


async def test_tahap2_jenis_dokumen_bertahan_di_simpanan():
    gudang = L.GudangMemori()
    s = await _sesi_berkas_belum_dipilah(gudang)
    s.jenis_dokumen = "struk_biaya"
    assert sesi_dari_dict(json.loads(json.dumps(sesi_ke_dict(s)))).jenis_dokumen == "struk_biaya"
