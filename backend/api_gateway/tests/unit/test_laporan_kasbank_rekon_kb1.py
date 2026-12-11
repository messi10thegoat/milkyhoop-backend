"""KB-1 (BE5, 11 Des): Transaksi Bank Terekonsiliasi / belum Terekonsiliasi — bentuk respons, kontrol vs GL independen, kabel rute, tanpa DB."""
import asyncio
from datetime import date, datetime
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.routers import laporan_kasbank as R
from app.services import laporan_kasbank as LK
from app.services import laporan_kasbank_rekon as LR

BCA = uuid4()
BA = uuid4()
REK = {"id": BA, "account_name": "BCA", "account_number": None, "bank_name": None, "account_type": "bank", "currency": "IDR", "is_active": True, "coa_id": BCA, "account_code": "1-10200"}
DARI, SAMPAI = date(2026, 12, 1), date(2026, 12, 31)


def row(no, tgl, d, k, rekon, bt=True, sesi=None):
    return {"line_id": uuid4(), "debit": D(d), "credit": D(k), "journal_id": uuid4(), "journal_number": no, "journal_date": tgl, "description": "uji", "source_type": "BANK_TRANSACTION",
            "bank_transaction_id": uuid4() if bt else None, "rekon": rekon, "reconciled_at": datetime(2026, 12, 8, 10) if rekon else None,
            "reconciled_session_id": sesi, "tanpa_catatan_bank": not bt}


SESI = uuid4()
ROWS = [row("J1", date(2026, 12, 2), 1000000, 0, True, sesi=SESI), row("J2", date(2026, 12, 3), 0, 300000, True, sesi=SESI),
        row("J3", date(2026, 12, 5), 0, 50000, False), row("J4", date(2026, 12, 6), 200000, 0, False, bt=False)]
GL = {"masuk": D(1200000), "keluar": D(350000)}


def test_terekonsiliasi_hanya_baris_rekon_dan_total_benar():
    r = LR.laporan("terekonsiliasi", REK, ROWS, DARI, SAMPAI, False, GL)
    assert [b["nomor"] for b in r["baris"]] == ["J1", "J2"] and r["jumlah_baris"] == 2
    assert r["total_masuk"]["nilai"] == 1000000 and r["total_keluar"]["nilai"] == 300000 and r["bersih"]["nilai"] == 700000
    assert r["baris"][0]["tanggal_rekon"] == "2026-12-08" and r["baris"][0]["sesi_id"] == str(SESI) and r["baris"][0]["tanpa_catatan_bank"] is False
    assert r["lawan_status"] == {"status": "belum", "jumlah_baris": 2, "total_masuk": LR.U(D(200000)), "total_keluar": LR.U(D(50000))}


def test_belum_memuat_jurnal_tanpa_catatan_bank_ditandai_jujur():
    r = LR.laporan("belum", REK, ROWS, DARI, SAMPAI, False, GL)
    assert [b["nomor"] for b in r["baris"]] == ["J3", "J4"]
    assert {b["nomor"]: b["tanpa_catatan_bank"] for b in r["baris"]} == {"J3": False, "J4": True}
    assert r["baris"][0]["tanggal_rekon"] is None and r["baris"][0]["sesi_id"] is None and r["baris"][1]["bank_transaction_id"] is None
    assert r["total_masuk"]["nilai"] == 200000 and r["total_keluar"]["nilai"] == 50000


def test_kontrol_independen_nol_bila_cocok_dan_terlihat_bila_gl_beda():
    ok = LR.laporan("belum", REK, ROWS, DARI, SAMPAI, False, GL)["kontrol"]
    assert ok["selisih"]["nilai"] == 0 and ok["dihitung"] is True and ok["mutasi_periode_masuk"]["nilai"] == 1200000
    beda = LR.laporan("belum", REK, ROWS, DARI, SAMPAI, False, {"masuk": D(1300000), "keluar": D(350000)})["kontrol"]
    assert beda["selisih"]["nilai"] == 100000                                   # kontrol merah: baris hilang dari laporan terlihat
    pot = LR.laporan("belum", REK, ROWS[:2], DARI, SAMPAI, True, GL)
    assert pot["kontrol"]["dihitung"] is False and pot["kontrol"]["selisih"]["nilai"] == 0 and pot["terpotong"] is True and pot["maks_baris"] == LK.MAKS_BARIS


def test_bentuk_respons_terkunci():
    r = LR.laporan("terekonsiliasi", REK, ROWS, DARI, SAMPAI, False, GL)
    assert set(r) == {"status", "rekening", "dari", "sampai", "baris", "jumlah_baris", "total_masuk", "total_keluar", "bersih", "lawan_status", "kontrol", "terpotong", "maks_baris", "satuan_text"}
    assert set(r["baris"][0]) == {"tanggal", "nomor", "uraian", "sumber", "journal_id", "bank_transaction_id", "masuk", "keluar", "tanpa_catatan_bank", "tanggal_rekon", "sesi_id"}
    assert set(r["kontrol"]) == {"mutasi_periode_masuk", "mutasi_periode_keluar", "selisih", "dihitung"} and r["satuan_text"] == "Rupiah"
    with pytest.raises(AssertionError):
        LR.laporan("lain", REK, ROWS, DARI, SAMPAI, False, GL)


def test_sql_baca_saja_per_tenant_efektif_dan_dua_penanda_rekon():
    q = LR.SQL_REKON
    assert q.lstrip().upper().startswith("SELECT") and "je.tenant_id = $1" in q and "b.tenant_id = $1" in q and "is_effective_journal(je.id)" in q
    assert "is_reconciled" in q and "reconciliation_status = 'RECONCILED'" in q and "b.status <> 'VOIDED'" in q and "b.bank_account_id = $6" in q
    assert "je.tenant_id = $1" in LR.SQL_TOTAL_GL and "is_effective_journal(je.id)" in LR.SQL_TOTAL_GL
    for sql in (q, LR.SQL_TOTAL_GL):
        for kata in ("INSERT", "UPDATE ", "DELETE"):
            assert kata not in sql.upper()


class _Conn:
    def __init__(self, rows, aktif=True):
        self.rows, self.aktif, self.dipanggil = rows, aktif, []

    async def fetchval(self, sql, *a):
        self.dipanggil.append("fetchval")
        return self.aktif if sql == LK.SQL_FLAG else date(2026, 12, 10)

    async def fetch(self, sql, *a):
        if sql == LK.SQL_REKENING:
            return [REK]
        assert sql == LR.SQL_REKON and a[1] == BCA and a[5] == BA and a[4] == LK.MAKS_BARIS + 1
        return self.rows

    async def fetchrow(self, sql, *a):
        assert sql == LR.SQL_TOTAL_GL
        return GL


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


def _jalan(monkeypatch, fn, conn):
    async def gp():
        return _Pool(conn)
    monkeypatch.setattr(R, "get_pool", gp)
    return asyncio.run(fn(_req(), bank_account_id=BA, dari=DARI, sampai=SAMPAI))


def test_rute_meneruskan_status_benar(monkeypatch):
    a = _jalan(monkeypatch, R.transaksi_terekonsiliasi, _Conn(ROWS))
    b = _jalan(monkeypatch, R.transaksi_belum_terekonsiliasi, _Conn(ROWS))
    assert a["status"] == "terekonsiliasi" and [x["nomor"] for x in a["baris"]] == ["J1", "J2"]
    assert b["status"] == "belum" and [x["nomor"] for x in b["baris"]] == ["J3", "J4"] and b["kontrol"]["selisih"]["nilai"] == 0


def test_rute_memotong_di_batas_dan_menandai(monkeypatch):
    banyak = [row(f"X{i}", date(2026, 12, 2), 1, 0, False) for i in range(LK.MAKS_BARIS + 1)]
    r = _jalan(monkeypatch, R.transaksi_belum_terekonsiliasi, _Conn(banyak))
    assert r["terpotong"] is True and r["jumlah_baris"] == LK.MAKS_BARIS and r["kontrol"]["dihitung"] is False


def test_rute_ditolak_bila_flag_mati(monkeypatch):
    from app.services.galat_berkode import GalatBerkode
    with pytest.raises(GalatBerkode):
        _jalan(monkeypatch, R.transaksi_terekonsiliasi, _Conn(ROWS, aktif=False))
