"""Butir 3 celah K&B: GET /api/reports/kasbank/rincian-beban (read-only, flag laporan_kasbank_v1). Bagian pembayaran dgn akun lawan bertipe beban."""
import inspect
from datetime import date
from decimal import Decimal as D
from uuid import uuid4

from app.routers import laporan_kasbank as R
from app.services import laporan_kasbank as LK

BCA, KAS, UTANG, B1, B2 = (uuid4() for _ in range(5))
J1, J2, J3, J4 = (uuid4() for _ in range(4))


def rek(coa, nama, jenis):
    return {"id": uuid4(), "account_name": nama, "account_number": None, "bank_name": None, "account_type": jenis, "currency": "IDR", "is_active": True, "coa_id": coa, "account_code": "1-1"}


def baris(jid, tgl, akun, d, k, no):
    return {"line_id": uuid4(), "account_id": akun, "debit": D(d), "credit": D(k), "memo": None, "line_number": 1, "journal_id": jid, "journal_number": no,
            "journal_date": tgl, "description": "uji", "source_type": "MANUAL", "created_at": None}


def lw(jid, akun, d, k, kode, nama, tipe, kb=False):
    return {"journal_id": jid, "account_id": akun, "debit": D(d), "credit": D(k), "account_code": kode, "account_name": nama, "account_type": tipe, "akun_kas_bank": kb}


REK = [rek(BCA, "BCA", "bank"), rek(KAS, "Kas", "cash")]
BARIS = [baris(J1, date(2026, 12, 2), BCA, 0, 300000, "J1"),      # listrik 100rb + air 200rb (beban)
         baris(J2, date(2026, 12, 3), BCA, 0, 500000, "J2"),      # bayar utang usaha (bukan beban)
         baris(J3, date(2026, 12, 4), KAS, 0, 50000, "J3"),       # listrik 50rb
         baris(J4, date(2026, 12, 5), BCA, 0, 200000, "J4"), baris(J4, date(2026, 12, 5), KAS, 200000, 0, "J4")]   # transfer BCA->Kas
LAWAN = [lw(J1, B1, 100000, 0, "6-1", "Listrik", "EXPENSE"), lw(J1, B2, 200000, 0, "6-2", "Air", "EXPENSE"),
         lw(J2, UTANG, 500000, 0, "2-1", "Utang Usaha", "PAYABLE"),
         lw(J3, B1, 50000, 0, "6-1", "Listrik", "EXPENSE"),
         lw(J4, KAS, 200000, 0, "1-1", "Kas", "CASH", True), lw(J4, BCA, 0, 200000, "1-2", "BCA", "CASH", True)]
PEC = LK.pecah_lawan(BARIS, LAWAN)
P = (date(2026, 12, 1), date(2026, 12, 31))


def test_hanya_bagian_beban_dan_kontrol_nol():
    r = LK.rincian_beban(REK, PEC, *P, False)
    assert r["total"]["nilai"] == 350000
    assert {b["nomor"] for k in r["kelompok"] for b in k["baris"]} == {"J1", "J3"}          # utang & transfer tak ikut
    assert [(a["kode"], a["jumlah"]["nilai"]) for a in r["per_akun"]] == [("6-1", 150000), ("6-2", 200000)]
    k = r["kontrol"]
    assert k["total_pembayaran"]["nilai"] == 1050000 and k["bukan_beban"]["nilai"] == 700000 and k["selisih"]["nilai"] == 0


def test_saring_satu_akun_beban_kontrol_tak_dihitung():
    r = LK.rincian_beban(REK, PEC, *P, False, "6-2")
    assert r["total"]["nilai"] == 200000 and [b["nomor"] for k in r["kelompok"] for b in k["baris"]] == ["J1"]
    assert r["kontrol"]["dihitung"] is False and r["kontrol"]["selisih"]["nilai"] == 0
    assert r["kelompok"][0]["baris"][0]["lawan"] == [{"kode": "6-2", "nama": "Air", "jumlah": {"nilai": 200000, "teks": r["kelompok"][0]["baris"][0]["lawan"][0]["jumlah"]["teks"]}}]


def test_tanpa_beban_kosong_dan_terpotong_tak_dikontrol():
    sepi = LK.pecah_lawan([BARIS[1]], [LAWAN[2]])
    r = LK.rincian_beban(REK, sepi, *P, True)
    assert r["kelompok"] == [] and r["total"]["nilai"] == 0 and r["kontrol"]["dihitung"] is False


def test_rute_get_cek_flag_dulu_dan_sql_lawan_memuat_tipe():
    assert "coa.account_type" in LK.SQL_LAWAN
    src = inspect.getsource(R._pecahan)
    assert src.index("LK.wajib_aktif(") < src.index("conn.fetch")
    assert "rincian_beban" in inspect.getsource(R.rincian_beban) and set(LK.TIPE_BEBAN) == {"EXPENSE", "OTHER_EXPENSE", "COGS"}


# ---- butir 5: Rekening Koran ----
def test_rekening_koran_saldo_berjalan_lawan_dan_kontrol():
    b = [x for x in BARIS if x["account_id"] == BCA]
    r = LK.rekening_koran(LK.rek_dict(REK[0]), D(1000000), b, LAWAN, D(1000000 - 300000 - 500000 - 200000), *P, False)
    assert [x["saldo"]["nilai"] for x in r["baris"]] == [700000, 200000, 0] and r["saldo_akhir"]["nilai"] == 0
    assert r["kontrol"]["selisih"]["nilai"] == 0 and r["jumlah_transaksi"] == 3
    assert r["baris"][0]["lawan_text"] == "6-1 Listrik, 6-2 Air" and r["baris"][1]["lawan_text"] == "2-1 Utang Usaha"
    assert r["baris"][2]["lawan"][0]["kode"] == "1-1"            # transfer ke Kas


def test_rekening_koran_selisih_gl_terlihat_dan_rute_cek_flag_dulu():
    b = [x for x in BARIS if x["account_id"] == BCA]
    r = LK.rekening_koran(LK.rek_dict(REK[0]), D(0), b, LAWAN, D(5), *P, False)
    assert r["kontrol"]["selisih"]["nilai"] != 0
    src = inspect.getsource(R.rekening_koran)
    assert src.index("LK.wajib_aktif(") < src.index("conn.fetch") and "current_balance" not in src
