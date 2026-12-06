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
    s.lampiran, s.jenis_dokumen = [{"id": "lmp-1", "status": "staging", "nama": "nota.pdf", "jenis": "application/pdf"}], "nota_pembelian_barang"  # v5 wajib nota (BUG-499 di agen)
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


async def _setuju(p, s, be, kartu_id):
    tok = aliran.pasang(aliran.Aliran())
    try:
        return await p.setujui(s, kartu_id, be, NYALA)
    finally:
        aliran.lepas(tok)


def _tulis(be, jalur):
    return [c for c in be.panggilan if c["metode"] == "POST" and c["jalur"] == jalur]


async def test_setuju_v5_belum_siap_harga_kosong_nol_tulis():
    p, s, be, kartu = await _kartu()
    ev = await _setuju(p, s, be, kartu[0]["kartu_id"])
    assert ev[0]["kode"] == "BELUM_SIAP" and not _tulis(be, "/api/items") and not _tulis(be, "/api/bills/v2")
    assert s.kartu[kartu[0]["kartu_id"]].status.value == "menunggu"


async def _siap(baru_pemasok=False, be=None):
    draf = {**DRAF, "pemasok": {"nama": "Knitto Cabang Holis"}} if baru_pemasok else DRAF
    be = be or be_v5()
    be.rute[("POST", "/api/items")] = JawabanBE(201, {"success": True, "data": {"id": "brg-baru"}})
    be.rute[("POST", "/api/vendors")] = JawabanBE(201, {"success": True, "data": {"id": "vnd-baru"}})
    p, s, be, kartu = await _kartu(draf, be)
    ev = await _ubah(p, s, be, kartu[0]["kartu_id"], {"versi": 1, "ubah": [{"op": "set", "path": "baris[1].harga", "nilai": 126000}]})
    return p, s, be, next(e for e in ev if e.get("jenis") == "kartu")["kartu_id"]


async def test_setuju_berlangkah_barang_baru_lalu_faktur_kunci_per_draf():
    p, s, be, kid = await _siap()
    k = s.kartu[kid]
    await _setuju(p, s, be, kid)
    it, bill = _tulis(be, "/api/items"), _tulis(be, "/api/bills/v2")
    assert len(it) == 1 and len(bill) == 1 and not _tulis(be, "/api/vendors")
    assert json.loads(it[0]["badan"]) == {"name": "Krah CVC Pique 24s Navy", "base_unit": "kg", "item_type": "goods", "track_inventory": True}
    assert it[0]["header"]["X-Idempotency-Key"] == V5.kunci_langkah(k.kunci_draf, "barang", "1")
    assert bill[0]["header"]["X-Idempotency-Key"] == V5.kunci_langkah(k.kunci_draf, "faktur")
    b = json.loads(bill[0]["badan"])
    assert [i.get("product_id") for i in b["items"]] == [PID, "brg-baru"] and b["vendor_id"] == VID and b["status"] == "draft"
    assert k.status.value == "selesai" and k.langkah_selesai == {"barang:1": "brg-baru"}
    assert be.panggilan.index(it[0]) < be.panggilan.index(bill[0])


async def test_setuju_sebagian_lalu_ulang_tak_menggandakan():
    p, s, be, kid = await _siap(baru_pemasok=True)
    be.rute[("POST", "/api/items")] = JawabanBE(422, {"detail": "Satuan tidak dikenal"})
    ev = await _setuju(p, s, be, kid)
    assert ev[0]["jenis"] == "setuju_sebagian" and ev[0]["gagal"]["langkah"] == "barang:1"
    assert ev[0]["selesai"] == {"pemasok": "vnd-baru"} and "Satuan tidak dikenal" in ev[0]["gagal"]["pesan"]
    assert s.kartu[kid].status.value == "menunggu" and not _tulis(be, "/api/bills/v2")
    be.rute[("POST", "/api/items")] = JawabanBE(201, {"success": True, "data": {"id": "brg-baru"}})
    await _setuju(p, s, be, kid)
    assert len(_tulis(be, "/api/vendors")) == 1 and len(_tulis(be, "/api/bills/v2")) == 1
    assert json.loads(_tulis(be, "/api/bills/v2")[0]["badan"])["vendor_id"] == "vnd-baru"
    kunci_item = {c["header"]["X-Idempotency-Key"] for c in _tulis(be, "/api/items")}
    assert len(kunci_item) == 1  # ulang langkah gagal = kunci SAMA


async def test_ubah_sesudah_sebagian_mewarisi_langkah_selesai():
    p, s, be, kid = await _siap(baru_pemasok=True)
    be.rute[("POST", "/api/items")] = JawabanBE(422, {"detail": "x"})
    await _setuju(p, s, be, kid)
    ev = await _ubah(p, s, be, kid, {"versi": 2, "ubah": [{"op": "set", "path": "dokumen.no_nota", "nilai": "OH-BARU"}]})
    kid2 = next(e for e in ev if e.get("jenis") == "kartu")["kartu_id"]
    be.rute[("POST", "/api/items")] = JawabanBE(201, {"success": True, "data": {"id": "brg-baru"}})
    await _setuju(p, s, be, kid2)
    assert len(_tulis(be, "/api/vendors")) == 1 and len(_tulis(be, "/api/bills/v2")) == 1
    assert s.kartu[kid2].kunci_draf == s.kartu[kid].kunci_draf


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


# ---------------------------------------------------------------- langkah 3: ubah draf (panel & obrolan = jalur SAMA)
def _tanpa_id(a):
    return {k: v for k, v in a.items() if k != "kartu_id"}


async def _ubah(p, s, be, kartu_id, badan):
    tok = aliran.pasang(aliran.Aliran())
    try:
        return await p.ubah_kartu(s, kartu_id, badan, be, NYALA)
    finally:
        aliran.lepas(tok)


async def test_ubah_panel_harga_kartu_baru_kunci_draf_diwariskan():
    p, s, be, kartu = await _kartu()
    lama = s.kartu[kartu[0]["kartu_id"]]
    n_calc = len([c for c in be.panggilan if c["jalur"] == "/api/bills/calculate"])
    ev = await _ubah(p, s, be, lama.kartu_id, {"versi": 1, "ubah": [{"op": "set", "path": "baris[1].harga", "nilai": 126000}], "sumber": "panel"})
    baru = next(e for e in ev if e.get("jenis") == "kartu")
    k2 = s.kartu[baru["kartu_id"]]
    assert lama.status.value == "basi" and baru["menggantikan"] == lama.kartu_id
    assert k2.kunci_draf == lama.kunci_draf and k2.kunci != lama.kunci
    a = baru["dokumen_kartu"]
    assert a["versi"] == 2 and a["kartu_id"] == k2.kartu_id
    assert a["baris"][1]["harga"]["nilai"] == 126000 and a["baris"][1]["harga"]["asal"] == "pengguna"
    calc = [c for c in be.panggilan if c["jalur"] == "/api/bills/calculate"]
    assert len(calc) == n_calc + 1  # pratinjau ulang server (angka bukan rumus paket)
    assert [i["price"] for i in json.loads(calc[-1]["badan"])["items"]] == [120000, 126000]
    assert a["perlu_diisi"] == []


async def test_ubah_pagar_b_barang_lama_409_nol_perubahan():
    p, s, be, kartu = await _kartu()
    kid = kartu[0]["kartu_id"]
    n = len(be.panggilan)
    ev = await _ubah(p, s, be, kid, {"versi": 1, "ubah": [{"op": "set", "path": "baris[0].dicatat_sebagai", "nilai": "biaya"}]})
    g = next(e for e in ev if e.get("jenis") == "galat")
    assert g["kode"] == "JENIS_BARANG_LAMA" and g["status_http"] == 409
    assert s.kartu[kid].status.value == "menunggu" and len(s.kartu) == 1 and len(be.panggilan) == n


async def test_ubah_versi_basi_409():
    p, s, be, kartu = await _kartu()
    ev = await _ubah(p, s, be, kartu[0]["kartu_id"], {"versi": 7, "ubah": [{"op": "set", "path": "dokumen.no_nota", "nilai": "X"}]})
    assert next(e for e in ev if e.get("jenis") == "galat")["kode"] == "VERSI_BASI"


async def test_pakai_saran_mengisi_harga_hanya_lewat_aksi():
    p, s, be, kartu = await _kartu()
    a = kartu[0]["dokumen_kartu"]
    sar = a["perlu_diisi"][0]["saran"][0]
    ev = await _ubah(p, s, be, kartu[0]["kartu_id"], {"versi": 1, "ubah": [{"op": "pakai_saran", "saran_id": sar["id"]}]})
    a2 = next(e for e in ev if e.get("jenis") == "kartu")["dokumen_kartu"]
    assert a2["baris"][1]["harga"]["nilai"] == sar["nilai"]


async def test_ubah_obrolan_sama_dengan_panel():
    ubah = [{"op": "set", "path": "baris[1].harga", "nilai": 126000}]
    p, s, be, kartu = await _kartu()
    ev = await _ubah(p, s, be, kartu[0]["kartu_id"], {"versi": 1, "ubah": ubah, "sumber": "panel"})
    panel = next(e for e in ev if e.get("jenis") == "kartu")["dokumen_kartu"]

    be2 = be_v5()
    p2 = Putaran(Registri(semua()), ModelPalsu([panggil(("usul_faktur_v5", DRAF)), teks("Kartu siap."),
                                               panggil(("ubah_draf", {"ubah": ubah})), teks("Harga krah 126 ribu.")]), AuditMemori())
    s2 = Sesi(sesi_id="s2", tenant_id="t", user_id="u")
    s2.lampiran, s2.jenis_dokumen = [{"id": "lmp-1", "status": "staging", "nama": "nota.pdf", "jenis": "application/pdf"}], "nota_pembelian_barang"  # v5 wajib nota (BUG-499 di agen)
    tok = aliran.pasang(aliran.Aliran())
    try:
        await p2.giliran(s2, "catat nota ini", be2, NYALA)
        ev2 = await p2.giliran(s2, "harga krah 126 ribu", be2, NYALA)
    finally:
        aliran.lepas(tok)
    model2 = p2.pemanggil
    assert "ubah_draf" in {t["name"] for t in model2.permintaan[2]["tools"]}  # ditawarkan saat kartu v5 menunggu
    assert "ubah_draf" not in {t["name"] for t in model2.permintaan[0]["tools"]}
    obrolan = next(e for e in ev2 if e.get("jenis") == "kartu")["dokumen_kartu"]
    assert _tanpa_id(obrolan) == _tanpa_id(panel)
    menunggu = [k for k in s2.kartu.values() if k.status.value == "menunggu"]
    assert len(menunggu) == 1 and len({k.kunci_draf for k in s2.kartu.values()}) == 1


async def test_tool_ubah_draf_tak_ditawarkan_tanpa_kartu_v5():
    p = Putaran(Registri(semua()), ModelPalsu([teks("Halo.")]), AuditMemori())
    s = Sesi(sesi_id="s3", tenant_id="t", user_id="u")
    tok = aliran.pasang(aliran.Aliran())
    try:
        await p.giliran(s, "halo", be_v5(), NYALA)
    finally:
        aliran.lepas(tok)
    nama = {t["name"] for t in p.pemanggil.permintaan[-1]["tools"]} if hasattr(p, "pemanggil") else set()
    assert "ubah_draf" not in nama


# ---------------------------------------------------------------- langkah 5: urungkan
async def _tersimpan(status_faktur="draft"):
    p, s, be, kid = await _siap()
    be.rute[("POST", "/api/bills/v2")] = JawabanBE(201, {"success": True, "data": {"id": "fb-1", "invoice_number": "FB-1"}})
    be.rute[("GET", "/api/bills/fb-1")] = JawabanBE(200, {"success": True, "data": {"id": "fb-1", "status": status_faktur}})
    be.rute[("DELETE", "/api/bills/fb-1")] = JawabanBE(200, {"success": True})
    ev = await _setuju(p, s, be, kid)
    return p, s, be, kid, ev


async def test_urungkan_draf_dalam_batas_hapus_lewat_rute_sama_master_tetap():
    p, s, be, kid, ev = await _tersimpan()
    assert ev[0]["urungkan_sampai"]
    ev2 = await p.urungkan(s, kid, be)
    d = [c for c in be.panggilan if c["metode"] == "DELETE"]
    assert ev2[0].get("diurungkan") is True and len(d) == 1 and d[0]["jalur"] == "/api/bills/fb-1"
    assert d[0]["header"]["X-Idempotency-Key"] == V5.kunci_langkah(s.kartu[kid].kunci_draf, "urungkan")
    assert not [c for c in be.panggilan if c["metode"] == "DELETE" and "/api/items" in c["jalur"]]  # master barang tetap
    ev3 = await p.urungkan(s, kid, be)  # ulang = tanpa DELETE kedua
    assert ev3[0].get("diurungkan") is True and len([c for c in be.panggilan if c["metode"] == "DELETE"]) == 1


async def test_urungkan_bukan_draf_409_nol_hapus():
    p, s, be, kid, _ = await _tersimpan(status_faktur="open")
    ev = await p.urungkan(s, kid, be)
    assert ev[0]["kode"] == "URUNGKAN_BUKAN_DRAF" and not [c for c in be.panggilan if c["metode"] == "DELETE"]


async def test_urungkan_lewat_batas_409():
    p, s, be, kid, _ = await _tersimpan()
    s.kartu[kid].urungkan_sampai -= 60
    ev = await p.urungkan(s, kid, be)
    assert ev[0]["kode"] == "URUNGKAN_LEWAT" and not [c for c in be.panggilan if c["metode"] == "DELETE"]


def test_peta_izin_urungkan_salin_rute_kartu():
    from app.middleware import permission_middleware as PM
    pola = [x for x in PM.__dict__.values() if isinstance(x, (list, tuple))]
    teks = repr(pola)
    assert "setuju|tolak|ubah|urungkan" in teks


async def test_barang_baru_biaya_ditolak_tanpa_kartu_fokus_pembelian():
    d = json.loads(json.dumps(DRAF))
    d["baris"][1]["dicatat_sebagai"] = "biaya"
    _p, _s, be, kartu = await _kartu(d)
    assert kartu == [] and not [c for c in be.panggilan if c["jalur"] == "/api/bills/calculate"]


async def test_nota_ganda_kartu_terblokir_setuju_nonaktif_ubah_nomor_membuka():
    """Asap TESTER 4 Des: Setuju PASTI diblok pagar nota ganda -> amplop blok DUPLIKAT_REF_VENDOR + jalan keluar; ubah no_nota membuka."""
    be = be_v5()
    lama = {"id": "fb-lama", "invoice_number": "PB-2612-0002", "ref_no": "OH031226189", "vendor_id": VID, "status": "draft"}
    be.rute[("GET", "/api/bills")] = lambda query=None, **_: JawabanBE(200, {"items": [lama] if (query or {}).get("search") == "OH031226189" else [],
                                                                         "total": 1})
    d = json.loads(json.dumps(DRAF))
    d["baris"][1]["harga"] = 126000
    p, s, be, kartu = await _kartu(d, be)
    a = kartu[0]["dokumen_kartu"]
    assert a["siap_simpan"] is False and a["blok"][0]["kode"] == "DUPLIKAT_REF_VENDOR" and "PB-2612-0002" in a["blok"][0]["pesan"]
    assert "Ubah nomor nota" in a["blok"][0]["pesan"]
    ev = await _setuju(p, s, be, kartu[0]["kartu_id"])
    assert ev[0]["kode"] == "BELUM_SIAP" and not _tulis(be, "/api/bills/v2")
    ev = await _ubah(p, s, be, kartu[0]["kartu_id"], {"versi": 1, "ubah": [{"op": "set", "path": "dokumen.no_nota", "nilai": "OH-BARU-1"}]})
    a2 = next(e for e in ev if e.get("jenis") == "kartu")["dokumen_kartu"]
    assert a2["siap_simpan"] is True and a2["blok"] == []


async def test_pratinjau_jurnal_barang_baru_membawa_jenis_hanya_di_preview_journal():
    """BE2 2b9d71003: preview-journal baris tanpa product_id menerima item_type/track_inventory -> jurnal = akun bawaan jenis itu."""
    d = json.loads(json.dumps(DRAF))
    d["baris"][1].update(dicatat_sebagai="non_inventory", harga=126000)
    _p, _s, be, _k = await _kartu(d)
    pj = json.loads([c for c in be.panggilan if c["jalur"] == "/api/bills/preview-journal"][-1]["badan"])["items"]
    baru = next(i for i in pj if not i.get("product_id"))
    assert baru["item_type"] == "non_inventory" and baru["track_inventory"] is False
    assert all("item_type" not in i for i in pj if i.get("product_id"))
    calc = json.loads([c for c in be.panggilan if c["jalur"] == "/api/bills/calculate"][-1]["badan"])["items"]
    assert all("item_type" not in i for i in calc)


# ── asap r232 kaos (MASTER 5 Des): dokumen + draf v5 → TANPA kartu buat_vendor terpisah; tanpa dokumen tetap jalan ──
VENDOR_BARU = {"name": "UJI TOKO ASAP", "vendor_type": "BADAN"}


def _be_vendor():
    be = be_v5()
    be.rute[("POST", "/api/vendors/preview")] = JawabanBE(200, {"success": True, "data": {"name": "UJI TOKO ASAP"}})
    return be


async def _giliran_vendor(staging: bool, izin=NYALA):
    p = Putaran(Registri(semua()), ModelPalsu([panggil(("buat_vendor", VENDOR_BARU)), teks("selesai")]), AuditMemori())
    s = Sesi(sesi_id="s2", tenant_id="t", user_id="u")
    if staging:
        s.lampiran = [{"id": "lmp-1", "status": "staging"}]
        s.jenis_dokumen = "nota_pembelian_barang"
    tok = aliran.pasang(aliran.Aliran())
    try:
        ev = await p.giliran(s, "catat nota ini" if staging else "buat vendor UJI TOKO ASAP", _be_vendor(), izin)
    finally:
        aliran.lepas(tok)
    return p, [e for e in ev if e.get("jenis") == "kartu"]


async def test_dokumen_v5_buat_vendor_diblok_satu_kartu_lewat_setuju():
    p, kartu = await _giliran_vendor(staging=True)
    assert kartu == []                                                  # tanpa kartu vendor terpisah
    assert any(b.hasil == "diblok_pagar:MASTER_LEWAT_V5" for b in p.audit.baris)


async def test_tanpa_dokumen_buat_vendor_tetap_jalan():
    _p, kartu = await _giliran_vendor(staging=False)
    assert len(kartu) == 1 and kartu[0]["tool"] == "buat_vendor"


async def test_dokumen_flag_v5_mati_buat_vendor_lama_tetap():
    _p, kartu = await _giliran_vendor(staging=True, izin=MATI_V5)
    assert len(kartu) == 1 and kartu[0]["tool"] == "buat_vendor"


def test_badan_v5_pemasok_baru_kirim_vendor_name_tanpa_id():
    """Rollback e6bf16493 (6 Des): pratinjau v5 pemasok BARU dulu tanpa vendor_id/vendor_name → BE nyata blok VENDOR_WAJIB → 0 kartu."""
    from app.milkybook.paket.pembelian import badan_v5
    b = badan_v5({"pemasok": {"nama": "UJI TOKO ASAP"}, "baris": [{"nama": "x", "qty": 1, "harga": 1000}], "jatuh_tempo": "2026-12-12"})
    assert b["vendor_name"] == "UJI TOKO ASAP" and "vendor_id" not in b
    b2 = badan_v5({"pemasok": {"vendor_id": VID, "nama": "knitto"}, "baris": []})
    assert b2["vendor_id"] == VID and "vendor_name" not in b2


async def test_bug499_di_agen_usul_faktur_v5_tanpa_lampiran_tanpa_kartu_arahkan_unggah():
    """MASTER 6 Des: teks tanpa dokumen -> agen; faktur pembelian TETAP hanya dari nota diunggah (kontrol merah: wajib_lampiran dilepas)."""
    be = be_v5()
    model = ModelPalsu([panggil(("usul_faktur_v5", DRAF)), teks("Silakan unggah nota.")])
    p = Putaran(Registri(semua()), model, AuditMemori())
    s = Sesi(sesi_id="s9", tenant_id="t", user_id="u")
    tok = aliran.pasang(aliran.Aliran())
    try:
        ev = await p.giliran(s, "catat pembelian benang 10 kg dari toko UJI", be, NYALA)
    finally:
        aliran.lepas(tok)
    assert not [e for e in ev if e.get("jenis") == "kartu"] and not s.kartu
    hasil = [b for r in model.permintaan[1:] for m in r["messages"] if m["role"] == "user" and isinstance(m["content"], list)
             for b in m["content"] if b.get("type") == "tool_result"]
    assert hasil and "DIUNGGAH" in json.dumps(hasil, ensure_ascii=False)
    assert not [c for c in be.panggilan if c["metode"] == "POST"]      # nol pratinjau/tulis


async def test_bug499_usul_ulang_saat_kartu_lama_menunggu_tetap_boleh():
    """Lampiran sudah diklaim kartu menunggu: model mengusulkan ulang (kartu lama BASI) -> TIDAK ditolak wajib_lampiran."""
    be = be_v5()
    p = Putaran(Registri(semua()), ModelPalsu([panggil(("usul_faktur_v5", DRAF)), teks("Kartu."), panggil(("usul_faktur_v5", DRAF)), teks("Kartu baru.")]), AuditMemori())
    s = Sesi(sesi_id="s10", tenant_id="t", user_id="u")
    s.lampiran, s.jenis_dokumen = [{"id": "lmp-1", "status": "staging", "nama": "nota.pdf", "jenis": "application/pdf"}], "nota_pembelian_barang"
    tok = aliran.pasang(aliran.Aliran())
    try:
        await p.giliran(s, "catat nota ini", be, NYALA)
        ev = await p.giliran(s, "usulkan ulang", be, NYALA)
    finally:
        aliran.lepas(tok)
    assert [e for e in ev if e.get("jenis") == "kartu"]
