"""Legacy /neraca + /laba-rugi -> report_engine PSAK di balik laporan_legacy_psak_v1 (BE3 9 Des 2026, GO pemilik via MASTER).
Kontrak bentuk respons legacy TETAP; total == PSAK; Σ rinci == total; periode dihormati; sabotase sumber lama -> merah."""
import inspect
from decimal import Decimal

from app.routers import reports as R
from app.services.report_engine import legacy_psak as LP


def _sec(total, akun=()):
    return {"total": total, "akun": [{"account_code": c, "account_name": n, "balance": b} for c, n, b in akun]}


BS = {
    "aset_lancar": {"kas_setara_kas": _sec(1000.4, [("1-10100", "Kas", 300.2), ("1-10200", "Bank BCA", 700.2)]),
                    "piutang_usaha": _sec(500.0), "persediaan": _sec(200.6), "lainnya": _sec(10.0), "total": 1711.0},
    "aset_tidak_lancar": {"aset_tetap": {"total": 900.0, "akun": [
        {"account_code": "1-20300", "account_name": "Kendaraan", "balance": 1000.0},
        {"account_code": "1-20900", "account_name": "Akumulasi Penyusutan", "balance": -100.0}]}, "total": 900.0},
    "total_aset": 2611.0,
    "liabilitas": {"jangka_pendek": {"utang_usaha": _sec(400.0), "lainnya": _sec(150.0, [("2-10300", "Utang PPh", -100.0), ("2-19999", "Utang lain", -50.0)]),
                                     "total": 550.0},
                   "jangka_panjang": {"akun": [], "total": 61.0}, "total": 611.0},
    "ekuitas": {"modal_disetor": _sec(1500.0), "saldo_laba": _sec(0.0), "laba_tahun_berjalan": 450.0, "lainnya": _sec(50.0), "total": 2000.0},
}


def test_neraca_kontrak_bentuk_dan_total_psak():
    r = R.NeracaResponse(**LP.neraca(BS, "2026-11", "30 November 2026", R._NERACA_CAT_BY_CODE.get)).model_dump()
    assert set(r) == set(R.NeracaResponse.model_fields)
    al = r["aset_lancar"]
    assert (al["kas"], al["bank"]) == (300, 700) and al["kas"] + al["bank"] == 1000
    assert al["total"] == al["kas"] + al["bank"] + al["piutang_usaha"] + al["persediaan"] + al["beban_dibayar_dimuka"] + al["uang_muka_pembelian"]
    at = r["aset_tetap"]
    assert (at["kendaraan"], at["total"], at["total_neto"], at["akum_penyusutan_kendaraan"]) == (1000, 1000, 900, 100)
    kjp = r["kewajiban_jangka_pendek"]
    assert (kjp["hutang_pajak"], kjp["hutang_usaha"], kjp["total"]) == (100, 450, 550)   # akun tak dikenal -> hutang_usaha
    assert r["total_kewajiban"] == 611
    ek = r["ekuitas"]
    assert ek["total"] == 2000 and ek["modal_awal"] + ek["setor_modal"] - ek["prive"] + ek["laba_ditahan"] + ek["laba_periode_berjalan"] == 2000
    assert r["total_aset"] == al["total"] + at["total_neto"] and r["is_balanced"]


M = {"revenue": Decimal("1820400"), "cogs_raw": Decimal("1638055.78"), "other_inc": Decimal("1000"), "other_exp_raw": Decimal("0"),
     "opex_raw": Decimal("-100540"), "net": Decimal("283884.22"),
     "opex_detail": [{"account_code": "6-1", "account_name": "Beban Gaji", "balance": Decimal("-150540")},
                     {"account_code": "6-2", "account_name": "Beban Sewa", "balance": Decimal("50000")}]}


def test_laba_rugi_kontrak_beban_negatif_dan_pendapatan_lain_terpisah():
    r = R.LabaRugiResponse(**LP.laba_rugi(M, "2026-12")).model_dump()
    assert set(r) == set(R.LabaRugiResponse.model_fields)
    assert (r["pendapatan_penjualan"], r["pendapatan_lainnya"], r["total_pendapatan"]) == (1820400, 1000, 1821400)
    assert (r["beban_gaji"], r["beban_sewa"], r["total_beban"]) == (-150540, 50000, -100540)   # beban negatif TIDAK hilang
    assert r["laba_kotor"] == 1820400 - 1638056
    assert r["laba_bersih"] == r["laba_operasional"] + r["pendapatan_lainnya"] - r["beban_bunga"]
    assert r["laba_operasional"] == r["laba_kotor"] - r["total_beban"]


def test_rute_flag_dulu_sebelum_sumber_lama_dan_periode_dihormati():
    """Sabotase: hapus cabang flag / pindah sesudah kueri lama / pakai tanggal hari ini -> MERAH."""
    n = inspect.getsource(R.get_neraca)
    assert n.index("_legacy_psak_nyala") < n.index("conn.fetch(")
    assert "generate_balance_sheet(conn, tenant_id, as_of.isoformat())" in n and "LP.neraca(" in n
    l = inspect.getsource(R.get_laba_rugi)
    assert l.index("_legacy_psak_nyala") < l.index("SELECT * FROM get_revenue_by_basis")
    assert "hitung_laba_rugi(conn, tenant_id, sd.isoformat(), ed.isoformat(), basis)" in l and "LP.laba_rugi(" in l
    assert LP.FLAG == "laporan_legacy_psak_v1"
    assert "tenant_features" in inspect.getsource(R._legacy_psak_nyala)


def test_neraca_akumulasi_dibagi_proporsional_peralatan_kendaraan():
    bs = dict(BS, aset_tidak_lancar={"aset_tetap": {"total": 1800.0, "akun": [
        {"account_code": "1-20300", "account_name": "Kendaraan", "balance": 1000.0},
        {"account_code": "1-20400", "account_name": "Peralatan", "balance": 1000.0},
        {"account_code": "1-20900", "account_name": "Akumulasi Penyusutan", "balance": -200.0}]}, "total": 1800.0})
    at = LP.neraca(bs, "2026-11", "30 November 2026", R._NERACA_CAT_BY_CODE.get)["aset_tetap"]
    assert (at["akum_penyusutan_peralatan"], at["akum_penyusutan_kendaraan"], at["akum_penyusutan_bangunan"]) == (100, 100, 0)
    assert at["total"] - at["akum_penyusutan_peralatan"] - at["akum_penyusutan_kendaraan"] == at["total_neto"] == 1800


def test_laba_rugi_margin_dari_laba_masing2():
    r = LP.laba_rugi(M, "2026-12")
    assert r["margin_laba_kotor"] == round(r["laba_kotor"] / r["total_pendapatan"] * 100, 2)
    assert r["margin_laba_bersih"] == round(r["laba_bersih"] / r["total_pendapatan"] * 100, 2)
    assert r["margin_laba_kotor"] != r["margin_laba_bersih"]


def test_flag_mati_atau_tak_aktif_berarti_sumber_lama():
    import asyncio

    class Conn:
        def __init__(self, ada): self.ada, self.sql = ada, None
        async def fetchval(self, sql, *a):
            self.sql = sql
            return self.ada and "enabled" in sql   # baris ada tapi enabled=false -> kueri wajib menyaring enabled
    assert asyncio.run(R._legacy_psak_nyala(Conn(False), "t")) is False
    c = Conn(True)
    assert asyncio.run(R._legacy_psak_nyala(c, "t")) is True and "AND enabled" in c.sql


def test_laba_bersih_dibulatkan_dari_psak_dan_footing_tetap():
    m = {"revenue": Decimal("10710631.72"), "cogs_raw": Decimal("0"), "other_inc": Decimal("0"), "other_exp_raw": Decimal("0"),
         "opex_raw": Decimal("0.40"), "net": Decimal("10710631.32"),
         "opex_detail": [{"account_code": "6-9", "account_name": "Beban ATK", "balance": Decimal("0.40")}]}
    r = LP.laba_rugi(m, "2026-11")
    assert r["laba_bersih"] == 10710631   # _r(10710631,32)
    m2 = dict(M, net=Decimal("10710631.72"), revenue=Decimal("10710631.72"), cogs_raw=Decimal("0"), other_inc=Decimal("0"),
              opex_raw=Decimal("0"), opex_detail=[])
    r2 = LP.laba_rugi(m2, "2026-11")
    assert r2["laba_bersih"] == 10710632   # kasus nyawit: bukan 10710631
    for x in (r, r2, LP.laba_rugi(M, "2026-12")):
        assert x["laba_kotor"] - x["total_beban"] + x["pendapatan_lainnya"] - x["beban_bunga"] == x["laba_bersih"]
        assert x["total_beban"] == sum(x[k] for k in ("beban_gaji", "beban_sewa", "beban_listrik", "beban_transportasi", "beban_penyusutan", "beban_lainnya"))
