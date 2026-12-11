"""Laporan Kas & Bank T1 (flag laporan_kasbank_v1): bentuk respons + kontrol total == GL, tanpa DB (fungsi murni)."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal as D
from uuid import uuid4

import pytest

from app.routers import laporan_kasbank as R
from app.services import laporan_kasbank as LK
from app.services.galat_berkode import GalatBerkode

BCA, KAS, LAWAN_JUAL, LAWAN_BIAYA, LAWAN_BIAYA2 = (uuid4() for _ in range(5))


def rek(coa, nama, jenis):
    return {"id": uuid4(), "account_name": nama, "account_number": None, "bank_name": None, "account_type": jenis, "currency": "IDR", "is_active": True, "coa_id": coa, "account_code": "1-1"}


REK = [rek(BCA, "BCA", "bank"), rek(KAS, "Kas", "cash")]


def baris(jid, tgl, akun, d, k, no="J1"):
    return {"line_id": uuid4(), "account_id": akun, "debit": D(d), "credit": D(k), "memo": None, "line_number": 1, "journal_id": jid, "journal_number": no,
            "journal_date": tgl, "description": "uji", "source_type": "MANUAL", "created_at": None}


def lawan(jid, akun, d, k, kode, nama, kb=False):
    return {"journal_id": jid, "account_id": akun, "debit": D(d), "credit": D(k), "account_code": kode, "account_name": nama, "akun_kas_bank": kb}


J1, J2, J3, J4 = (uuid4() for _ in range(4))
BARIS = [baris(J1, date(2026, 12, 2), BCA, 1000000, 0, "J1"), baris(J2, date(2026, 12, 3), BCA, 0, 300000, "J2"),
         baris(J3, date(2026, 12, 5), KAS, 0, 50000, "J3"), baris(J4, date(2026, 12, 6), BCA, 0, 200000, "J4"), baris(J4, date(2026, 12, 6), KAS, 200000, 0, "J4")]
LAWAN = [lawan(J1, LAWAN_JUAL, 0, 1000000, "4-1", "Penjualan"), lawan(J2, LAWAN_BIAYA, 100000, 0, "6-1", "Listrik"), lawan(J2, LAWAN_BIAYA2, 200000, 0, "6-2", "Air"),
         lawan(J3, LAWAN_BIAYA, 50000, 0, "6-1", "Listrik"), lawan(J4, KAS, 200000, 0, "1-1", "Kas", True), lawan(J4, BCA, 0, 200000, "1-2", "BCA", True)]
PEC = LK.pecah_lawan(BARIS, LAWAN)


def test_daftar_kas_total_sama_gl_dan_bentuk():
    d = LK.daftar_kas(REK, {BCA: D(500000), KAS: D("-1000")}, date(2026, 12, 9))
    assert set(d) == {"per_tanggal", "per_tanggal_text", "baris", "subtotal", "total", "satuan_text", "kontrol"}
    assert d["total"]["nilai"] == 499000 and d["kontrol"]["selisih"]["nilai"] == 0
    assert d["baris"][1]["saldo"] == {"nilai": -1000, "teks": "(1.000)"} and d["baris"][0]["jenis_text"] == "Bank"
    assert {s["jenis"] for s in d["subtotal"]} == {"bank", "cash"}


def test_histori_saldo_berjalan_dan_kontrol_nol():
    h = LK.histori(LK.rek_dict(REK[0]), D(100000), [b for b in BARIS if b["account_id"] == BCA], D(600000), date(2026, 12, 1), date(2026, 12, 31), False)
    assert [x["saldo"]["nilai"] for x in h["baris"]] == [1100000, 800000, 600000]
    assert h["saldo_akhir"]["nilai"] == 600000 == h["kontrol"]["saldo_buku_besar"]["nilai"] and h["kontrol"]["selisih"]["nilai"] == 0
    assert h["total_masuk"]["nilai"] == 1000000 and h["total_keluar"]["nilai"] == 500000
    assert set(h["baris"][0]) == {"tanggal", "nomor", "uraian", "memo", "sumber", "journal_id", "masuk", "keluar", "saldo"}


def test_histori_selisih_terlihat_bila_gl_beda_dan_tak_dihitung_bila_terpotong():
    kw = dict(rek=LK.rek_dict(REK[0]), saldo_awal=D(0), baris_sql=BARIS[:1], dari=date(2026, 12, 1), sampai=date(2026, 12, 31))
    assert LK.histori(saldo_gl_akhir=D(900000), terpotong=False, **kw)["kontrol"]["selisih"]["nilai"] == 100000
    k = LK.histori(saldo_gl_akhir=D(900000), terpotong=True, **kw)["kontrol"]
    assert k["selisih"]["nilai"] == 0 and k["dihitung"] is False


def test_alokasi_jumlah_bagian_persis_sama_dengan_jumlah():
    assert sum(LK._alokasi(D(100), [D(1), D(1), D(1)])) == 100
    p = [x for x in PEC if x["baris"]["journal_id"] == J2][0]
    assert p["arah"] == "keluar" and sum(l["jumlah"] for l in p["lawan"]) == 300000 == p["jumlah"]


def test_ringkasan_pembayaran_silang_total_kolom_sama_mutasi_keluar():
    r = LK.ringkasan("keluar", "akun", REK, PEC, date(2026, 12, 1), date(2026, 12, 31))
    # BCA keluar = 300.000 (J2) + 200.000 (J4, lawan Kas); Kas keluar = 50.000 (J3)
    assert r["total_per_rekening"][0]["nilai"] == 500000 and r["total_per_rekening"][1]["nilai"] == 50000 and r["total"]["nilai"] == 550000
    listrik = [b for b in r["baris"] if b["nama"] == "Listrik"][0]
    assert listrik["per_rekening"][0]["nilai"] == 100000 and listrik["per_rekening"][1]["nilai"] == 50000 and listrik["total"]["nilai"] == 150000
    assert set(r) == {"arah", "kelompok", "dari", "sampai", "kolom", "baris", "total_per_rekening", "total", "satuan_text", "total_transfer_antar_rekening", "terpotong", "maks_baris"}


def test_ringkasan_penerimaan_per_bulan():
    r = LK.ringkasan("masuk", "bulan", REK, PEC, date(2026, 12, 1), date(2026, 12, 31))
    assert [b["nama"] for b in r["baris"]] == ["2026-12"] and r["total"]["nilai"] == 1200000      # 1.000.000 (BCA) + 200.000 (Kas, transfer dari BCA)


def test_rincian_dan_subtotal():
    r = LK.rincian("keluar", REK, PEC, date(2026, 12, 1), date(2026, 12, 31), False)
    assert [k["rekening"]["nama"] for k in r["kelompok"]] == ["BCA", "Kas"] and r["kelompok"][0]["subtotal"]["nilai"] == 500000 and r["total"]["nilai"] == 550000
    assert set(r["kelompok"][0]["baris"][0]) == {"tanggal", "nomor", "uraian", "sumber", "journal_id", "jumlah", "transfer_antar_rekening", "lawan"}


def test_arus_kas_akun_kontrol_saldo_awal_plus_bersih_sama_saldo_akhir():
    # bersih = +1.000.000 -300.000 -50.000 (transfer BCA->Kas: +200.000 -200.000 saling meniadakan) = +650.000 ; awal 1.000.000 -> akhir 1.650.000
    a = LK.arus_kas_akun(PEC, D(1000000), D(1650000), date(2026, 12, 1), date(2026, 12, 31), False)
    assert a["arus_bersih"]["nilai"] == 650000 and a["saldo_akhir"]["nilai"] == 1650000 and a["kontrol"]["selisih"]["nilai"] == 0
    assert sum(b["bersih"]["nilai"] for b in a["baris"] if b["kas_bank"]) == 0                       # transfer internal netral
    assert LK.arus_kas_akun(PEC, D(1000000), D(1600000), date(2026, 12, 1), date(2026, 12, 31), False)["kontrol"]["selisih"]["nilai"] == 50000


def test_jurnal_tanpa_lawan_disebut_tanpa_lawan():
    p = LK.pecah_lawan([baris(J1, date(2026, 12, 2), BCA, 0, 70000)], [])
    assert p[0]["lawan"][0]["nama"] == "Tanpa lawan" and p[0]["lawan"][0]["jumlah"] == 70000


def test_periode_bawaan_dan_terbalik():
    assert LK.periode(None, None, date(2026, 12, 9)) == (date(2026, 12, 1), date(2026, 12, 9))
    with pytest.raises(GalatBerkode) as e:
        LK.periode(date(2026, 12, 9), date(2026, 12, 1), date(2026, 12, 9))
    assert (e.value.status_code, e.value.code) == (422, "PERIODE_TERBALIK")


class _C:
    def __init__(self, flag):
        self.flag = flag

    async def fetchval(self, sql, *a):
        assert sql == LK.SQL_FLAG and a == ("t1", LK.FLAG)
        return self.flag


def test_flag_mati_404_berkode():
    with pytest.raises(GalatBerkode) as e:
        asyncio.run(LK.wajib_aktif(_C(False), "t1"))
    assert (e.value.status_code, e.value.code) == (404, "FITUR_BELUM_AKTIF")
    asyncio.run(LK.wajib_aktif(_C(True), "t1"))


def test_semua_rute_cek_flag_dulu_dan_sql_aman():
    for fn in (R.daftar_kas, R.histori_bank, R._pecahan):
        src = inspect.getsource(fn)
        assert src.index("LK.wajib_aktif(") < src.index("conn.fetch"), fn.__name__
    for q in (LK.SQL_SALDO, LK.SQL_BARIS):
        assert "is_effective_journal(je.id)" in q and "je.tenant_id = $1" in q
    assert "journal_date < $3" in LK.SQL_SALDO_SEBELUM and "journal_date <= $3" in LK.SQL_SALDO
    assert "b.tenant_id = $1" in LK.SQL_LAWAN
    assert "current_balance" not in inspect.getsource(LK) + inspect.getsource(R)           # Law 16: bukan cache saldo


def test_rute_terdaftar_get_saja_di_bawah_api_reports():
    paths = {(r.path, tuple(sorted(r.methods))) for r in R.router.routes}
    assert paths == {(f"/kasbank/{n}", ("GET",)) for n in ("daftar-kas", "histori-bank", "ringkasan-penerimaan", "ringkasan-pembayaran", "rincian-penerimaan", "rincian-pembayaran", "rincian-beban", "rekening-koran", "arus-kas-akun", "transaksi-terekonsiliasi", "transaksi-belum-terekonsiliasi", "giro-mundur", "export")}


def test_daftar_kas_kontrol_independen_selisih_terlihat():
    d = LK.daftar_kas(REK, {BCA: D(500000), KAS: D(1000)}, date(2026, 12, 9), saldo_gl_coa_kas=D(600000))
    assert d["kontrol"]["dihitung"] is True and d["kontrol"]["saldo_buku_besar"]["nilai"] == 600000 and d["kontrol"]["selisih"]["nilai"] == -99000
    ok = LK.daftar_kas(REK, {BCA: D(500000), KAS: D(1000)}, date(2026, 12, 9), saldo_gl_coa_kas=D(501000))
    assert ok["kontrol"]["selisih"]["nilai"] == 0
    assert "chart_of_accounts" in LK.SQL_SALDO_COA_KAS and "is_cash = true" in LK.SQL_SALDO_COA_KAS and "bank_accounts" not in LK.SQL_SALDO_COA_KAS


def test_rekening_nonaktif_ikut_hanya_bila_bersaldo():
    mati = {**rek(uuid4(), "Lama", "bank"), "is_active": False}
    mati0 = {**rek(uuid4(), "Lama0", "bank"), "is_active": False}
    d = LK.daftar_kas(REK + [mati, mati0], {BCA: D(1), KAS: D(2), mati["coa_id"]: D(7)}, date(2026, 12, 9))
    assert [b["nama"] for b in d["baris"]] == ["BCA", "Kas", "Lama"] and d["baris"][2]["aktif"] is False and d["total"]["nilai"] == 10


def test_ringkasan_memuat_terpotong_dan_total_transfer():
    r = LK.ringkasan("keluar", "akun", REK, PEC, date(2026, 12, 1), date(2026, 12, 31), True)
    assert r["terpotong"] is True and r["maks_baris"] == LK.MAKS_BARIS
    assert r["total_transfer_antar_rekening"]["nilai"] == 200000          # J4: BCA -> Kas
    assert LK.ringkasan("masuk", "bulan", REK, PEC, date(2026, 12, 1), date(2026, 12, 31))["terpotong"] is False


def test_rincian_menandai_transfer_antar_rekening():
    r = LK.rincian("keluar", REK, PEC, date(2026, 12, 1), date(2026, 12, 31), False)
    tanda = {b["nomor"]: b["transfer_antar_rekening"] for k in r["kelompok"] for b in k["baris"]}
    assert tanda == {"J2": False, "J4": True, "J3": False} and r["total_transfer_antar_rekening"]["nilai"] == 200000


def test_router_meneruskan_terpotong_dan_kontrol_gl():
    src = inspect.getsource(R.ringkasan_penerimaan) + inspect.getsource(R.ringkasan_pembayaran)
    assert src.count("potong") >= 4 and "_, _, _" not in src
    assert "SQL_SALDO_COA_KAS" in inspect.getsource(R.daftar_kas)


# ---------------------------------------------------------------- B0b (BE5, 10 Des): kontrol.penjelas_text + kontrol.akun_tanpa_rekening
AKUN = [{"kode": "1-10300", "nama": "Kas Toko Lama", "saldo": D(250000)}, {"kode": "1-10400", "nama": "Kas Kecil Gudang", "saldo": D("-5000")}]


def test_b0b_selisih_dijelaskan_dengan_akun_tanpa_rekening():
    d = LK.daftar_kas(REK, {BCA: D(500000), KAS: D(1000)}, date(2026, 12, 9), D(746000), AKUN)
    k = d["kontrol"]
    assert k["selisih"]["nilai"] == -245000
    assert k["akun_tanpa_rekening"] == [{"kode": "1-10300", "nama": "Kas Toko Lama", "saldo_text": "250.000"},
                                        {"kode": "1-10400", "nama": "Kas Kecil Gudang", "saldo_text": "(5.000)"}]
    assert "245.000" in k["penjelas_text"] and "1-10300 Kas Toko Lama" in k["penjelas_text"] and "2 akun" in k["penjelas_text"] and "lebih kecil" in k["penjelas_text"]


def test_b0b_penjelas_cocok_tak_dihitung_dan_selisih_tanpa_sebab_akun():
    ok = LK.daftar_kas(REK, {BCA: D(500000), KAS: D(1000)}, date(2026, 12, 9), D(501000), [])["kontrol"]
    assert ok["akun_tanpa_rekening"] == [] and ok["penjelas_text"].startswith("Total sama")
    td = LK.daftar_kas(REK, {BCA: D(1)}, date(2026, 12, 9))["kontrol"]
    assert td["dihitung"] is False and "tidak dihitung" in td["penjelas_text"] and td["akun_tanpa_rekening"] == []
    lain = LK.daftar_kas(REK, {BCA: D(500000)}, date(2026, 12, 9), D(400000), [])["kontrol"]
    assert "lebih besar" in lain["penjelas_text"] and "filter" in lain["penjelas_text"]


def test_b0b_banyak_akun_diringkas_di_kalimat_tapi_daftar_penuh():
    banyak = [{"kode": f"1-{i}", "nama": f"A{i}", "saldo": D(1000)} for i in range(8)]
    k = LK.daftar_kas(REK, {BCA: D(0)}, date(2026, 12, 9), D(8000), banyak)["kontrol"]
    assert len(k["akun_tanpa_rekening"]) == 8 and "dan 3 akun lain" in k["penjelas_text"]


def test_b0b_sql_baca_saja_per_tenant_efektif_dan_tanpa_rekening():
    q = LK.SQL_AKUN_TANPA_REKENING
    assert q.lstrip().upper().startswith("SELECT") and "coa.tenant_id = $1" in q and "je.tenant_id = $1" in q
    assert "is_effective_journal(je.id)" in q and "is_cash = true" in q
    assert "NOT EXISTS (SELECT 1 FROM bank_accounts ba WHERE ba.tenant_id = $1 AND ba.coa_id = coa.id)" in q
    assert "HAVING SUM(jl.debit - jl.credit) <> 0" in q
    for kata in ("INSERT", "UPDATE", "DELETE"):
        assert kata not in q.upper()


def test_b0b_response_model_menahan_bentuk_dan_tak_membuang_medan_lama():
    d = LK.daftar_kas(REK, {BCA: D(500000), KAS: D(1000)}, date(2026, 12, 9), D(746000), AKUN)
    m = R.DaftarKasOut(**d).model_dump()
    assert set(m["kontrol"]) >= {"saldo_buku_besar", "selisih", "dihitung", "sumber", "penjelas_text", "akun_tanpa_rekening"}
    assert set(m) >= {"per_tanggal", "baris", "subtotal", "total", "satuan_text"} and m["baris"][0]["nama"] == "BCA"
    assert set(m["kontrol"]["akun_tanpa_rekening"][0]) == {"kode", "nama", "saldo_text"}
    # kontrol merah: model MENOLAK respons tanpa medan baru (alat ukur bisa gagal)
    buruk = {**d, "kontrol": {k: v for k, v in d["kontrol"].items() if k != "penjelas_text"}}
    with pytest.raises(Exception):
        R.DaftarKasOut(**buruk)
    assert 'response_model=DaftarKasOut' in inspect.getsource(R).split("async def daftar_kas")[0].rsplit("@router", 1)[1]


def test_b0b_rute_membaca_akun_tanpa_rekening_sesudah_cek_flag():
    src = inspect.getsource(R.daftar_kas)
    assert "LK.SQL_AKUN_TANPA_REKENING" in src and src.index("LK.wajib_aktif(") < src.index("LK.SQL_AKUN_TANPA_REKENING")


# --- UKUR-L1-vs-T1 12 Des: jurnal SALDO AWAL rekening bukan penerimaan (sama dgn L1 KLA.ARGS_SALDO_AWAL), dilipat ke saldo awal periode ---
def _ob(jid, akun, d):
    b = baris(jid, date(2026, 12, 1), akun, d, 0, "OB-BA-1")
    b["source_type"] = "BANK_OPENING_BALANCE"
    return b


def test_pisah_saldo_awal_keluar_dari_mutasi_dan_masuk_saldo_awal():
    JOB = uuid4()
    sisa, awal = LK.pisah_saldo_awal(BARIS + [_ob(JOB, BCA, 500000)], {BCA: D(1000000)})
    assert len(sisa) == len(BARIS) and all(b["source_type"] == "MANUAL" for b in sisa)
    assert awal[BCA] == D(1500000)
    sisa2, awal2 = LK.pisah_saldo_awal([_ob(JOB, KAS, 299000)], {})
    assert sisa2 == [] and awal2[KAS] == D(299000)


def test_pisah_saldo_awal_satu_sumber_dengan_L1():
    from app.services import kasbank_laporan_arus as KLA
    for st in KLA.ARGS_SALDO_AWAL:
        b = _ob(uuid4(), BCA, 1); b["source_type"] = st
        assert LK.pisah_saldo_awal([b], {})[0] == []


def test_ringkasan_penerimaan_tanpa_saldo_awal_dan_arus_kas_akun_tetap_seimbang():
    JOB = uuid4()
    sisa, awal = LK.pisah_saldo_awal(BARIS + [_ob(JOB, BCA, 500000)], {BCA: D(1000000)})
    pec = LK.pecah_lawan(sisa, LAWAN + [lawan(JOB, LAWAN_JUAL, 0, 500000, "3-9", "Ekuitas saldo awal")])
    r = LK.ringkasan("masuk", "akun", REK, pec, date(2026, 12, 1), date(2026, 12, 31))
    assert r["total"]["nilai"] == 1200000 and not [b for b in r["baris"] if b["nama"] == "Ekuitas saldo awal"]
    # akhir GL = 1.000.000 + 500.000 (OB) + 650.000 (bersih mutasi) ; awal dilipat 1.500.000 → kontrol 0
    a = LK.arus_kas_akun(pec, sum(awal.values(), D(0)), D(2150000), date(2026, 12, 1), date(2026, 12, 31), False)
    assert a["kontrol"]["selisih"]["nilai"] == 0


# --- MASTER 12 Des: rekening koran/histori — OB rekening = baris PEMBUKA (saldo awal), bukan mutasi; total masuk tanpa OB; kontrol GL 0 ---
def test_histori_saldo_awal_rekening_jadi_pembuka_bukan_mutasi():
    JOB = uuid4()
    bca = [b for b in BARIS if b["account_id"] == BCA]
    h = LK.histori(LK.rek_dict(REK[0]), D(100000), [_ob(JOB, BCA, 500000)] + bca, D(1100000), date(2026, 12, 1), date(2026, 12, 31), False)
    assert h["saldo_awal"]["nilai"] == 600000 and h["saldo_awal_catatan"] == "Termasuk saldo awal rekening " + LK.tg.angka_laporan(D(500000), 0)
    assert [x["nomor"] for x in h["baris"]] == ["J1", "J2", "J4"] and h["total_masuk"]["nilai"] == 1000000
    assert [x["saldo"]["nilai"] for x in h["baris"]] == [1600000, 1300000, 1100000] and h["kontrol"]["selisih"]["nilai"] == 0
    tanpa = LK.histori(LK.rek_dict(REK[0]), D(100000), bca, D(600000), date(2026, 12, 1), date(2026, 12, 31), False)
    assert tanpa["saldo_awal_catatan"] is None


def test_rekening_koran_lawan_tetap_sejajar_sesudah_ob_dibuang():
    JOB = uuid4()
    bca = [b for b in BARIS if b["account_id"] == BCA]
    k = LK.rekening_koran(LK.rek_dict(REK[0]), D(100000), [_ob(JOB, BCA, 500000)] + bca, LAWAN + [lawan(JOB, LAWAN_JUAL, 0, 500000, "3-9", "Ekuitas saldo awal")],
                          D(1100000), date(2026, 12, 1), date(2026, 12, 31), False)
    assert k["jumlah_transaksi"] == 3 and k["baris"][0]["nomor"] == "J1" and "Penjualan" in k["baris"][0]["lawan_text"]
    assert all("Ekuitas saldo awal" not in r["lawan_text"] for r in k["baris"]) and k["kontrol"]["selisih"]["nilai"] == 0
