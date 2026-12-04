"""MilkyBook v5 langkah 2 — tool usul_faktur_v5 (KONTRAK-MILKYBOOK-DRAF-v5 §12; flag milkybook_draf_v5 gelap). Nol HTTP/LLM/DB."""
import json

from app.milkybook.inti import aliran
from app.milkybook.inti.audit import AuditMemori
from app.milkybook.inti.pelaksana import JawabanBE
from app.milkybook.inti.putaran import Putaran, Sesi
from app.milkybook.inti.registri import Registri
from app.milkybook.inti.router import izin_berfitur
from app.milkybook.paket import draf_v5 as V5
from app.milkybook.paket import pembelian as PB
from app.milkybook.paket import semua

from .conftest import BEPalsu, ModelPalsu, izin_semua, panggil, teks

VID, PID = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
NYALA = izin_berfitur(izin_semua, {PB.FLAG, V5.FLAG})
MATI_V5 = izin_berfitur(izin_semua, {PB.FLAG})

DRAF = {"pemasok": {"vendor_id": VID, "nama": "knitto"}, "no_nota": "OH031226189", "tanggal": "2026-12-03", "jatuh_tempo": "2026-12-03",
        "pajak": "tanpa", "total_nota": 2821980,
        "baris": [{"product_id": PID, "nama": "cvc", "pendek": "CVC Pique", "qty": 13, "satuan": "kg", "harga": 120000,
                   "dicatat_sebagai": "biaya"},                                   # model mencoba memindah jenis barang LAMA (pagar b)
                  {"nama": "Krah CVC Pique 24s Navy", "pendek": "Krah", "qty": 2, "satuan": "kg", "dicatat_sebagai": "persediaan",
                   "alasan": "Bahan produksi"}]}

HITUNG = {"success": True, "data": {"ok": True, "blocks": [], "subtotal": 1560000.0, "tax_amount": 0.0, "total_amount": 1560000.0,
                                    "items": [{"line_number": 1, "qty": 13.0, "price": 120000.0, "total": 1560000.0}]}}
JURNAL = {"journal_lines": [{"account_name": "Persediaan Barang", "account_code": "1-1400", "debit": 1560000.0, "credit": 0},
                            {"account_name": "Hutang Usaha", "account_code": "2-1100", "debit": 0, "credit": 1560000.0}],
          "warnings": [], "subtotal": 1560000.0, "tax_amount": 0.0, "total_amount": 1560000.0}


def be_v5():
    return BEPalsu({
        ("POST", "/api/bills/calculate"): JawabanBE(200, HITUNG),
        ("POST", "/api/bills/preview-journal"): JawabanBE(200, JURNAL),
        ("GET", f"/api/vendors/{VID}"): JawabanBE(200, {"success": True, "data": {"id": VID, "name": "Knitto Cabang Holis"}}),
        ("GET", f"/api/items/{PID}"): JawabanBE(200, {"success": True, "data": {"id": PID, "name": "CVC Pique Hexagon 24s Navy", "item_type": "goods"}}),
        ("GET", "/api/bills"): JawabanBE(200, {"items": [], "total": 0}),
        ("POST", "/api/bills/v2"): JawabanBE(201, {"success": True, "data": {"id": "x"}}),
    })


async def _kartu(draf=DRAF, be=None):
    be = be or be_v5()
    p = Putaran(Registri(semua()), ModelPalsu([panggil(("usul_faktur_v5", draf)), teks("Kartu siap.")]), AuditMemori())
    s = Sesi(sesi_id="s1", tenant_id="t", user_id="u")
    tok = aliran.pasang(aliran.Aliran())
    try:
        ev = await p.giliran(s, "catat nota ini", be, NYALA)
    finally:
        aliran.lepas(tok)
    return p, s, be, [e for e in ev if e.get("jenis") == "kartu"]


async def test_tool_v5_hanya_bila_flag_dan_menggantikan_tool_lama():
    reg = Registri(semua())
    nyala = {t.nama for t in await reg.tools_untuk(NYALA)}
    mati = {t.nama for t in await reg.tools_untuk(MATI_V5)}
    tanpa = {t.nama for t in await reg.tools_untuk(izin_semua)}             # fitur tak diketahui = perilaku lama persis
    assert "usul_faktur_v5" in nyala and "buat_faktur_pembelian_draf" not in nyala
    assert "usul_faktur_v5" not in mati and "buat_faktur_pembelian_draf" in mati
    assert "usul_faktur_v5" not in tanpa and "buat_faktur_pembelian_draf" in tanpa


async def test_kartu_v5_amplop_angka_server_pagar_b_dan_akan_dibuat():
    _p, s, be, kartu = await _kartu()
    assert len(kartu) == 1
    a = kartu[0]["dokumen_kartu"]
    k = s.kartu[kartu[0]["kartu_id"]]
    assert a["skema"] == "draf-tinjau/1" and a["kartu_id"] == k.kartu_id
    # pratinjau: hanya baris BERHARGA; barang baru tanpa product_id
    calc = json.loads([c for c in be.panggilan if c["jalur"] == "/api/bills/calculate"][0]["badan"])
    assert [i.get("product_id") for i in calc["items"]] == [PID] and calc["vendor_id"] == VID and calc["ref_no"] == "OH031226189"
    b0, b1 = a["baris"]
    # pagar b: barang LAMA = nama & jenis dari master, terkunci; masukan model 'biaya' diabaikan
    assert b0["barang"]["nilai"]["nama"] == "CVC Pique Hexagon 24s Navy" and b0["dicatat_sebagai"]["nilai"] == "persediaan"
    assert b0["dicatat_sebagai"]["terkunci"] is True and b1["dicatat_sebagai"]["terkunci"] is False
    # angka = hitung server apa adanya; jurnal = preview-journal
    assert a["angka"]["total"]["nilai"] == 1560000 and b0["jumlah"]["nilai"] == 1560000 and b1["jumlah"]["nilai"] is None
    assert [x["akun"]["kode"] for x in a["jurnal_rencana"]["baris"]] == ["1-1400", "2-1100"]
    assert a["akan_dibuat"]["barang"] == ["Krah CVC Pique 24s Navy"] and a["akan_dibuat"]["pemasok"] == []
    assert a["siap_simpan"] is False and a["perlu_diisi"][0]["path"] == "baris[1].harga"
    # pagar a: saran ada, harga TETAP kosong
    assert a["perlu_diisi"][0]["saran"] and b1["harga"]["nilai"] is None


async def test_setuju_v5_belum_tersedia_nol_tulis():
    p, s, be, kartu = await _kartu()
    tok = aliran.pasang(aliran.Aliran())
    try:
        ev = await p.setujui(s, kartu[0]["kartu_id"], be, NYALA)
    finally:
        aliran.lepas(tok)
    assert not [c for c in be.panggilan if c["jalur"] == "/api/bills/v2"]
    assert "SETUJU_V5_BELUM" in json.dumps(ev)


async def test_periksa_v5_barang_baru_tanpa_jenis_atau_ppn_tanpa_kode_tanpa_kartu():
    tanpa_jenis = json.loads(json.dumps(DRAF))
    del tanpa_jenis["baris"][1]["dicatat_sebagai"]
    _p, _s, _be, kartu = await _kartu(tanpa_jenis)
    assert kartu == []
    ppn = {**DRAF, "pajak": "ppn11"}
    _p, _s, _be, kartu = await _kartu(ppn)
    assert kartu == []


async def test_pemasok_baru_tanpa_vendor_id_masuk_akan_dibuat():
    baru = {**DRAF, "pemasok": {"nama": "Knitto Cabang Holis"}}
    _p, _s, be, kartu = await _kartu(baru)
    a = kartu[0]["dokumen_kartu"]
    assert a["akan_dibuat"]["pemasok"] == ["Knitto Cabang Holis"]
    assert "vendor_id" not in json.loads([c for c in be.panggilan if c["jalur"] == "/api/bills/calculate"][0]["badan"])
