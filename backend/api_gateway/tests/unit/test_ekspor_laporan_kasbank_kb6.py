"""KB-6 (BE5, 11 Des): ekspor xlsx/csv laporan Kas & Bank — berkas == layar, bentuk tabel, kabel rute, flag ganda, izin reports·E. Tanpa DB."""
import asyncio
import csv
import io
import re
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.middleware import permission_middleware as PM
from app.routers import laporan_kasbank as R
from app.services import ekspor_laporan_kasbank as EK
from app.services import laporan_kasbank as LK
from app.services import laporan_kasbank_rekon as LR
from app.services.galat_berkode import GalatBerkode

BCA, KAS, LJ, LB = (uuid4() for _ in range(4))


def rek(coa, nama, jenis):
    return {"id": uuid4(), "account_name": nama, "account_number": "123", "bank_name": "BCA", "account_type": jenis, "currency": "IDR", "is_active": True, "coa_id": coa, "account_code": "1-1"}


REK = [rek(BCA, "BCA", "bank"), rek(KAS, "Kas", "cash")]
J1, J2 = uuid4(), uuid4()


def b(jid, tgl, akun, d, k, no):
    return {"line_id": uuid4(), "account_id": akun, "debit": D(d), "credit": D(k), "memo": None, "line_number": 1, "journal_id": jid, "journal_number": no,
            "journal_date": tgl, "description": "uji " + no, "source_type": "MANUAL", "created_at": None}


def lw(jid, akun, d, k, kode, nama):
    return {"journal_id": jid, "account_id": akun, "debit": D(d), "credit": D(k), "account_code": kode, "account_name": nama, "akun_kas_bank": False}


BARIS = [b(J1, date(2026, 12, 2), BCA, 1000000, 0, "J1"), b(J2, date(2026, 12, 3), BCA, 0, 300000, "J2")]
PEC = LK.pecah_lawan(BARIS, [lw(J1, LJ, 0, 1000000, "4-1", "Penjualan"), lw(J2, LB, 300000, 0, "6-1", "Listrik")])
DARI, SAMPAI = date(2026, 12, 1), date(2026, 12, 31)
RR = [{"line_id": uuid4(), "debit": D(1000000), "credit": D(0), "journal_id": J1, "journal_number": "J1", "journal_date": date(2026, 12, 2), "description": "x", "source_type": "BANK_TRANSACTION",
       "bank_transaction_id": uuid4(), "rekon": True, "reconciled_at": None, "reconciled_session_id": None, "tanpa_catatan_bank": False}]
LAP = {
    "daftar-kas": LK.daftar_kas(REK, {BCA: D(700000), KAS: D(5000)}, DARI, D(705000), []),
    "histori-bank": LK.histori(LK.rek_dict(REK[0]), D(0), BARIS, D(700000), DARI, SAMPAI, False),
    "ringkasan-penerimaan": LK.ringkasan("masuk", "akun", REK, PEC, DARI, SAMPAI),
    "ringkasan-pembayaran": LK.ringkasan("keluar", "bulan", REK, PEC, DARI, SAMPAI),
    "rincian-penerimaan": LK.rincian("masuk", REK, PEC, DARI, SAMPAI, False),
    "rincian-pembayaran": LK.rincian("keluar", REK, PEC, DARI, SAMPAI, True),
    "arus-kas-akun": LK.arus_kas_akun(PEC, D(0), D(700000), DARI, SAMPAI, False),
    "transaksi-terekonsiliasi": LR.laporan("terekonsiliasi", REK[0], RR, DARI, SAMPAI, False, {"masuk": D(1000000), "keluar": D(0)}),
    "transaksi-belum-terekonsiliasi": LR.laporan("belum", REK[0], RR, DARI, SAMPAI, False, {"masuk": D(1000000), "keluar": D(0)}),
}


from tests.unit import test_laporan_kasbank_rincian_beban as _RB    # fixture butir 3/5 (bentuk dari service asli)
LAP["rincian-beban"] = _RB.LK.rincian_beban(_RB.REK, _RB.PEC, *_RB.P, False)
LAP["rekening-koran"] = _RB.LK.rekening_koran(_RB.LK.rek_dict(_RB.REK[0]), _RB.D(1000000), [x for x in _RB.BARIS if x["account_id"] == _RB.BCA], _RB.LAWAN, _RB.D(0), *_RB.P, False)


def test_ekspor_beban_dan_koran_memuat_akun_dan_kontrol():
    k, b, bw = EK.TABEL["rincian-beban"](LAP["rincian-beban"])
    assert k[4] == "Akun beban" and any("Listrik" in str(r[4]) for r in b) and any("Total beban" in str(x) for r in bw for x in r)
    assert any("Selisih" in str(x) for r in bw for x in r)
    k, b, bw = EK.TABEL["rekening-koran"](LAP["rekening-koran"])
    assert k[3] == "Akun lawan" and b[0][2] == "Saldo awal" and "Listrik" in b[1][3]


def test_semua_laporan_punya_tabel_dan_lebar_baris_sama():
    assert set(LAP) == set(EK.LAPORAN) == set(EK.TABEL)
    for nama, d in LAP.items():
        kolom, baris, bawah = EK.TABEL[nama](d)
        assert kolom and all(len(r) == len(kolom) for r in baris), nama
        assert isinstance(bawah, list)


def test_angka_adalah_sel_angka_dan_sama_dengan_layar():
    kolom, baris, _ = EK.TABEL["histori-bank"](LAP["histori-bank"])
    assert [r[4].nilai for r in baris[1:]] == [D(1000000), D(0)] and baris[1][4] == "1.000.000"        # teks layar + angka mentah
    k, br, bw = EK.TABEL["daftar-kas"](LAP["daftar-kas"])
    assert br[0][4].nilai == D(700000) and any("Total" in str(x) for r in bw for x in r)


def test_csv_tabel_murni_angka_mesin_dan_xlsx_memuat_total():
    from openpyxl import load_workbook
    from app.services import ekspor_laporan_persediaan as ELP
    kolom, baris, bawah = EK.TABEL["arus-kas-akun"](LAP["arus-kas-akun"])
    rows = list(csv.reader(io.StringIO(ELP.bangun_csv(kolom, baris, bawah).decode("utf-8-sig"))))
    assert rows[0] == kolom and rows[1][4] == "0" and len(rows) == 1 + len(baris)           # CSV = tabel murni
    assert rows[2][2:] == ["1000000", "0", "1000000"] and rows[3][4] == "-300000"             # angka mesin, minus "-"
    ws = load_workbook(io.BytesIO(ELP.bangun_xlsx("arus", kolom, baris, bawah))).active
    nilai = [[c.value for c in r] for r in ws.iter_rows()]
    assert any(r[1] == "Saldo akhir" and r[4] == 700000 for r in nilai)


def test_ringkasan_per_bulan_dan_terpotong_diberi_catatan():
    k, br, bw = EK.TABEL["ringkasan-pembayaran"](LAP["ringkasan-pembayaran"])
    assert k[0] == "Bulan" and br[0][0] == "2026-12"
    k2, br2, bw2 = EK.TABEL["rincian-pembayaran"](LAP["rincian-pembayaran"])
    assert any("terpotong" in str(x) for r in bw2 for x in r)


def test_rekon_menandai_tanpa_catatan_bank():
    lap = LR.laporan("belum", REK[0], [{**RR[0], "rekon": False, "bank_transaction_id": None, "tanpa_catatan_bank": True}], DARI, SAMPAI, False, {"masuk": D(1000000), "keluar": D(0)})
    _, baris, _ = EK.TABEL["transaksi-belum-terekonsiliasi"](lap)
    assert baris[0][-1] == "Tanpa catatan bank"


def test_izin_rute_ekspor_adalah_reports_E():
    ada = [(pola, m, mod, aksi) for (pola, m, mod, aksi) in PM.ROUTE_PERMISSIONS if re.match(pola, "/api/reports/kasbank/export")]
    assert ada and ada[0][2:] == ("reports", "E") and "GET" in ada[0][1]


# ---- kabel rute dengan pool palsu
class _Conn:
    def __init__(self, flag_ekspor=True, flag_lap=True):
        self.fe, self.fl = flag_ekspor, flag_lap

    async def fetchval(self, sql, *a):
        if sql == LK.SQL_FLAG:
            return self.fe if a[1] == EK.FLAG else self.fl
        return date(2026, 12, 10)

    async def fetch(self, sql, *a):
        if sql == LK.SQL_REKENING:
            return REK
        return []


class _Pool:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class _CM:
            async def __aenter__(s):
                return c

            async def __aexit__(s, *e):
                return False
        return _CM()


def _req():
    return SimpleNamespace(state=SimpleNamespace(user={"tenant_id": "t-uji"}))


def _ekspor(monkeypatch, conn, **kw):
    async def gp():
        return _Pool(conn)
    monkeypatch.setattr(R, "get_pool", gp)
    # loader palsu: kembalikan data tetap (rute loader sudah diuji sendiri) tapi PASTIKAN terpanggil dengan argumen benar
    dipanggil = {}

    async def loader(request, **k):
        dipanggil.update(k)
        return LAP["arus-kas-akun"]
    monkeypatch.setattr(R, "arus_kas_akun", loader)
    arg = dict(laporan="arus-kas-akun", format="csv", bank_account_id=None, dari=DARI, sampai=SAMPAI, per_tanggal=None, kelompok="akun", jenis=None)
    arg.update(kw)
    return asyncio.run(R.ekspor_kasbank(_req(), **arg)), dipanggil


def test_rute_ekspor_csv_dan_xlsx_dan_header(monkeypatch):
    r, dp = _ekspor(monkeypatch, _Conn())
    assert r.media_type.startswith("text/csv") and "kasbank-arus-kas-akun.csv" in r.headers["content-disposition"] and r.headers["x-ekspor-jumlah"] == "3"
    assert dp["dari"] == DARI and dp["sampai"] == SAMPAI
    x, _ = _ekspor(monkeypatch, _Conn(), format="xlsx")
    assert x.media_type.endswith("spreadsheetml.sheet") and x.body[:2] == b"PK"


def test_rute_ekspor_menolak_flag_mati_laporan_format_dan_param_wajib(monkeypatch):
    with pytest.raises(GalatBerkode) as e:
        _ekspor(monkeypatch, _Conn(flag_ekspor=False))
    assert e.value.code == "FITUR_BELUM_AKTIF"
    with pytest.raises(GalatBerkode):
        _ekspor(monkeypatch, _Conn(flag_lap=False))
    with pytest.raises(GalatBerkode) as e2:
        _ekspor(monkeypatch, _Conn(), laporan="tak-ada")
    assert e2.value.field == "laporan"
    with pytest.raises(GalatBerkode) as e3:
        _ekspor(monkeypatch, _Conn(), format="pdf")
    assert e3.value.field == "format"
    with pytest.raises(GalatBerkode) as e4:
        _ekspor(monkeypatch, _Conn(), laporan="histori-bank")
    assert e4.value.field == "bank_account_id"


@pytest.mark.parametrize("laporan,loader", [("daftar-kas", "daftar_kas"), ("histori-bank", "histori_bank"), ("ringkasan-penerimaan", "ringkasan_penerimaan"),
                                            ("ringkasan-pembayaran", "ringkasan_pembayaran"), ("rincian-penerimaan", "rincian_penerimaan"),
                                            ("rincian-pembayaran", "rincian_pembayaran"), ("arus-kas-akun", "arus_kas_akun"),
                                            ("rincian-beban", "rincian_beban"), ("rekening-koran", "rekening_koran")])
def test_tiap_laporan_memanggil_loader_yang_benar(monkeypatch, laporan, loader):
    async def gp():
        return _Pool(_Conn())
    monkeypatch.setattr(R, "get_pool", gp)
    dipanggil = []
    for nama in ("daftar_kas", "histori_bank", "ringkasan_penerimaan", "ringkasan_pembayaran", "rincian_penerimaan", "rincian_pembayaran", "arus_kas_akun", "rincian_beban", "rekening_koran"):
        async def f(request, _n=nama, **k):
            dipanggil.append(_n)
            return LAP[laporan]
        monkeypatch.setattr(R, nama, f)
    r = asyncio.run(R.ekspor_kasbank(_req(), laporan=laporan, format="csv", bank_account_id=uuid4(), dari=DARI, sampai=SAMPAI, per_tanggal=None, kelompok="akun", jenis=None, akun_kode=None))
    assert dipanggil == [loader] and r.status_code == 200
