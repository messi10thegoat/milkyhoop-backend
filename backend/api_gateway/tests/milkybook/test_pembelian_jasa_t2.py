"""Pembelian generik tahap 2 (flag gelap milkybook_jasa_v1): baris jasa/jasa_angkut, skema sempit saat flag mati, ganti klasifikasi
dengan peringatan + alasan wajib + jejak, akun angkut dari peran FREIGHT_IN_PURCHASE (baca /items/default-accounts). Nol HTTP/LLM/DB."""
import pytest

from app.milkybook.inti.pelaksana import JawabanBE
from app.milkybook.inti.registri import Registri, _FITUR
from app.milkybook.inti.router import izin_berfitur
from app.milkybook.paket import draf_v5 as V5
from app.milkybook.paket import pembelian as PB
from app.milkybook.paket import semua

from .conftest import izin_semua

JASA = izin_berfitur(izin_semua, {PB.FLAG, V5.FLAG, V5.FLAG_JASA})
TANPA_JASA = izin_berfitur(izin_semua, {PB.FLAG, V5.FLAG})


def _enum(t):
    return set(t.skema["properties"]["baris"]["items"]["properties"]["dicatat_sebagai"]["enum"])


async def test_skema_jasa_hanya_bila_flag_jasa():
    reg = Registri(semua())
    nyala = {t.nama: t for t in await reg.tools_untuk(JASA)}["usul_faktur_v5"]
    mati = {t.nama: t for t in await reg.tools_untuk(TANPA_JASA)}["usul_faktur_v5"]
    assert {"jasa", "jasa_angkut"} <= _enum(nyala)
    assert _enum(mati) == V5.KODE_JENIS  # flag mati = enum lama persis
    assert "jasa" not in str(mati.untuk_api())


def _draf(jenis="jasa_angkut"):
    return {"versi": 1, "dokumen": {"pemasok": {"id": None, "nama": "ABN Kargo", "baru": True}, "pajak": "ppn11"},
            "baris": [{"barang": {"id": None, "nama": "Ongkos kirim Bandung-Manado", "baru": True}, "pendek": "Ongkir",
                       "qty": 18, "satuan": "kg", "harga": 59541, "dicatat_sebagai": jenis}]}


def test_ubah_jasa_angkut_wajib_alasan_dan_jejak():
    tok = _FITUR.set(frozenset({V5.FLAG_JASA}))
    try:
        with pytest.raises(V5.GalatUbah) as e:
            V5.terapkan_ubah(_draf(), [{"op": "set", "path": "baris[0].dicatat_sebagai", "nilai": "jasa"}])
        assert e.value.kode == "ALASAN_WAJIB" and "PSAK 14" in e.value.pesan
        d = V5.terapkan_ubah(_draf(), [{"op": "set", "path": "baris[0].dicatat_sebagai", "nilai": "jasa", "alasan": "kiriman sampel"}])
        b = d["baris"][0]
        assert b["dicatat_sebagai"] == "jasa"
        assert b["ubah_jenis"] == {"dari": "jasa_angkut", "ke": "jasa", "alasan": "kiriman sampel"}
        assert "jasa_angkut -> jasa (alasan: kiriman sampel)" in PB._catatan_jejak(d)
        # kembali ke bawaan = jejak hilang
        d2 = V5.terapkan_ubah(d, [{"op": "set", "path": "baris[0].dicatat_sebagai", "nilai": "jasa_angkut"}])
        assert "ubah_jenis" not in d2["baris"][0] and PB._catatan_jejak(d2) is None
    finally:
        _FITUR.reset(tok)


def test_jasa_ditolak_saat_flag_mati():
    tok = _FITUR.set(frozenset())
    try:
        with pytest.raises(V5.GalatUbah) as e:
            V5.terapkan_ubah(_draf("persediaan"), [{"op": "set", "path": "baris[0].dicatat_sebagai", "nilai": "jasa"}])
        assert e.value.kode == "NILAI_TAK_SAH"
    finally:
        _FITUR.reset(tok)


def test_pratinjau_jurnal_jasa_angkut_bawa_akun_angkut():
    p = {"pemasok": {"nama": "ABN"}, "pajak": "ppn11", "tax_code_id": "t1",
         "baris": [{"nama": "Ongkir", "qty": 18, "harga": 59541, "dicatat_sebagai": "jasa_angkut"},
                   {"nama": "Admin", "qty": 1, "harga": 20000, "dicatat_sebagai": "jasa"}]}
    baris = [{"barang": {"id": None}, **b} for b in p["baris"]]
    out = PB.badan_jurnal_v5(p, baris, "akun-angkut")
    assert out["items"][0]["item_type"] == "service" and out["items"][0]["purchase_account_id"] == "akun-angkut"
    assert out["items"][1]["item_type"] == "service" and "purchase_account_id" not in out["items"][1]


class _Pel:
    def __init__(self, data):
        self.data = data

    async def kirim(self, metode, jalur, badan=None, **kw):
        assert (metode, jalur) == ("GET", "/api/items/default-accounts")
        return JawabanBE(200, {"success": True, "data": self.data})


async def test_akun_angkut_dari_default_accounts():
    assert await PB.akun_angkut(_Pel({"default_freight_in_account_id": "a1"})) == "a1"
    assert await PB.akun_angkut(_Pel({})) is None


def test_admin_resi_ekspedisi_wajib_jasa_angkut():
    p = {"pemasok": {"nama": "ABN"}, "jatuh_tempo": "2026-12-19",
         "baris": [{"nama": "Ongkos kirim 18 kg", "qty": 18, "harga": 59541, "dicatat_sebagai": "jasa_angkut"},
                   {"nama": "Biaya admin", "qty": 1, "harga": 20000, "dicatat_sebagai": "jasa"}]}
    assert "jasa_angkut" in PB.periksa_v5(p) and "PSAK 14" in PB.periksa_v5(p)
    p["baris"][1]["dicatat_sebagai"] = "jasa_angkut"
    assert PB.periksa_v5(p) is None
    # dokumen tanpa ongkos angkut: admin jasa biasa tetap sah
    q = {"pemasok": {"nama": "Notaris"}, "jatuh_tempo": "2026-12-19",
         "baris": [{"nama": "Biaya admin akta", "qty": 1, "harga": 50000, "dicatat_sebagai": "jasa"}]}
    assert PB.periksa_v5(q) is None


# ── Tahap 3b: struk lunas -> kartu Usul Biaya (jalur biaya v2 yang ada) ──

async def test_usul_biaya_hanya_bila_flag_jasa():
    reg = Registri(semua())
    nyala = {t.nama for t in await reg.tools_untuk(JASA)}
    mati = {t.nama for t in await reg.tools_untuk(TANPA_JASA)}
    assert "usul_biaya" in nyala and "usul_biaya" not in mati
    assert "struk_biaya" in reg.jenis_berkas_semua(frozenset({PB.FLAG, V5.FLAG, V5.FLAG_JASA}))
    assert "struk_biaya" not in reg.jenis_berkas_semua(frozenset({PB.FLAG, V5.FLAG}))  # kontrol: flag mati = ditolak seperti lama


def test_lengkapi_biaya_pakai_pilihan_server_bukan_model():
    pr = {"dari": {"id": "11111111-1111-1111-1111-111111111111", "nama": "Kas Kecil"},
          "akun": {"id": "22222222-2222-2222-2222-222222222222", "nama": "Beban BBM"}}
    out = PB.lengkapi_biaya({"untuk": "BBM", "jumlah": 150000, "tanggal": "", "dari_id": "tebakan", "akun_id": None}, pr)
    assert out == {"untuk": "BBM", "jumlah": 150000, "dari_id": pr["dari"]["id"], "akun_id": pr["akun"]["id"]}
    kosong = PB.lengkapi_biaya({"untuk": "BBM", "jumlah": 1, "dari_id": "x"}, {"dari": None, "akun": None})
    assert "dari_id" not in kosong and "akun_id" not in kosong  # server kosong = tetap kosong (Setuju -> 422 berkode)


def test_badan_biaya_buang_id_bukan_uuid_dan_periksa():
    b = PB.badan_biaya({"untuk": "Parkir", "jumlah": 5000, "dari_id": "kas", "akun_id": "22222222-2222-2222-2222-222222222222", "tanggal": ""})
    assert b == {"untuk": "Parkir", "jumlah": 5000, "akun_id": "22222222-2222-2222-2222-222222222222"}
    assert PB.periksa_biaya({"untuk": "x", "jumlah": 0})
    assert PB.periksa_biaya({"untuk": "x", "jumlah": 1, "tanggal": "7/12/2026"})
    assert PB.periksa_biaya({"untuk": "x", "jumlah": 1, "tanggal": "2026-12-07"}) is None
    assert PB.lampiran_ke_biaya({"data": {"id": "33333333-3333-3333-3333-333333333333"}}) == \
        "/api/expenses/33333333-3333-3333-3333-333333333333/attachments"
    assert PB.lampiran_ke_biaya({"data": {}}) is None


async def test_kirim_pratinjau_get_pakai_query():
    from app.milkybook.inti.putaran import _kirim_pratinjau
    reg = Registri(semua())
    t, pr = reg.ambil("usul_biaya"), reg.ambil("pratinjau_biaya_struk")

    class P:
        async def kirim(self, metode, jalur, *, query=None, badan=None, header=None):
            self.c = (metode, jalur, query, badan)
            return JawabanBE(200, {})
    p = P()
    await _kirim_pratinjau(p, t, pr, pr.jalur, {"untuk": "BBM", "jumlah": 150000, "dari_id": "x"})
    assert p.c == ("GET", "/api/milkybook/v2/biaya/pratinjau", {"untuk": "BBM", "jumlah": 150000}, None)
