"""K&B #8 penyesuaian selisih rekonsiliasi (flag gelap rekon_penyesuaian_v1). Tiruan tak mengevaluasi SQL; SQL/jurnal diuji nyata di PG."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from app.routers import bank_reconciliation as R
from app.services import jurnal_daftar as JD
from app.services import kasbank_tulis as KT
from app.services import pagar_akun_modul as PAM
from app.services import rekon_penyesuaian as P
from app.services import rekon_selisih as RS

BEBAN, PEND, KAS, COA = uuid4(), uuid4(), uuid4(), uuid4()


class C:
    def __init__(self, tercocok=0, periode=None, **akun):
        self.tercocok, self.periode, self.akun, self.sql = tercocok, periode, akun, []

    async def fetchval(self, sql, *a):
        assert sql == RS.SQL_TERCOCOK_BERTANDA
        return self.tercocok

    async def fetch(self, sql, tid, ids):
        assert sql == P.SQL_AKUN
        dasar = {BEBAN: "EXPENSE", PEND: "OTHER_INCOME", KAS: "ASSET"}
        return [{"id": i, "account_code": "x", "name": "n", "account_type": dasar[i], "is_active": True, "is_header": False, **self.akun} for i in ids if i in dasar]

    async def fetchrow(self, sql, *a):
        if sql == P.SQL_REKENING:
            return {"id": a[0], "coa_id": COA, "account_code": "1-1", "name": "BCA"}
        assert sql == P.SQL_PERIODE
        return self.periode


@pytest.fixture(autouse=True)
def tanpa_pagar(monkeypatch):
    async def ok(*a, **k):
        return []
    monkeypatch.setattr(PAM, "pagar_akun_modul", ok)
    monkeypatch.setattr(KT, "tolak_kas_minus_baris", ok)


def sesi(akhir):
    return {"id": uuid4(), "account_id": uuid4(), "statement_beginning_balance": D(1000), "statement_ending_balance": D(str(akhir)), "statement_end_date": date(2026, 11, 30)}


def adj(akun, n):
    return NS(type="other", amount=n, description=" ket ", account_id=str(akun))


def run(c, s, a):
    return asyncio.run(P.rencana(c, "t", s, a))


def seimbang(r):
    return sum(b[1] for b in r["baris"]) == sum(b[2] for b in r["baris"])


def test_selisih_kurang_jadi_beban_dan_bank_dikredit():
    r = run(C(), sesi("993.50"), [adj(BEBAN, -6.5)])
    assert not r["blocks"] and r["selisih"] == D("-6.50") and seimbang(r)
    assert r["baris"][0][:3] == (COA, 0, D("6.50")) and r["baris"][1][:3] == (BEBAN, D("6.50"), 0)


def test_campuran_dua_arah_netto_pas():
    r = run(C(), sesi(1004), [adj(PEND, 10), adj(BEBAN, -6)])
    assert not r["blocks"] and seimbang(r) and r["baris"][0][:3] == (COA, D("4.00"), 0)
    t = P.tampil(r)
    assert t["can_complete"] and t["difference"] == 4.0 and len(t["journal_lines"]) == 3 and t["journal_date"] == "2026-11-30"


@pytest.mark.parametrize("akhir,a,akun,kode", [
    (990, [adj(BEBAN, -9.99)], {}, "REKON_PENYESUAIAN_TIDAK_PAS"), (990, [adj(BEBAN, 10)], {}, "REKON_PENYESUAIAN_TIDAK_PAS"),
    (1000, [adj(BEBAN, -1)], {}, "REKON_PENYESUAIAN_TAK_PERLU"), (990, [adj(KAS, -10)], {}, "REKON_AKUN_TIDAK_SAH"),
    (990, [adj(uuid4(), -10)], {}, "REKON_AKUN_TIDAK_SAH"), (990, [adj(BEBAN, -10)], {"is_header": True}, "REKON_AKUN_TIDAK_SAH"),
    (990, [adj(BEBAN, -10)], {"is_active": False}, "REKON_AKUN_TIDAK_SAH"), (990, [adj(BEBAN, -10), adj(BEBAN, 0)], {}, "REKON_NOMINAL_NOL"),
    (990, [], {}, "SELISIH_REKONSILIASI")])
def test_penghalang(akhir, a, akun, kode):
    r = run(C(**akun), sesi(akhir), a)
    assert [b["code"] for b in r["blocks"]] == [kode] and not r["baris"]


def test_periode_tutup():
    r = run(C(periode={"status": "CLOSED", "period_name": "Nov"}), sesi(990), [adj(BEBAN, -10)])
    assert r["blocks"][0]["code"] == "PERIODE_DITUTUP" and not r["baris"]


def test_flag_mati_pagar_lama_dan_kabel():
    src = inspect.getsource(R.complete_session)
    assert "boleh = bool(body.adjustments) and await RP.aktif" in src and "blok_selesai(" in src and "FOR UPDATE" in R.SQL_SESI_KUNCI
    assert src.index("pg_advisory_xact_lock") < src.index("RP.rencana(") < src.index("RP.tulis(")
    assert "readonly=True" in inspect.getsource(R.preview_complete_session) and "FITUR_BELUM_AKTIF" in inspect.getsource(R.preview_complete_session)
    assert "REK-%" in RS.SQL_TERCOCOK_BANYAK and "ra.tenant_id = $2" in RS.SQL_TERCOCOK_BANYAK


def test_pembalik_umum_ditolak_untuk_jurnal_rek():
    j = {"status": "POSTED", "source_type": "RECONCILIATION_ADJUSTMENT", "journal_number": "REK-AB", "reversed_by_id": None, "reversal_of_id": None}
    assert "Kas & Bank" in JD.alasan_tak_bisa_balik(j) and JD.alasan_tak_bisa_balik({**j, "journal_number": "JV-1"}) is None


def test_buat_sesi_idempoten_berkunci():
    src = inspect.getsource(R._buat_sesi)
    assert src.index('"REKON_SESI"') < src.index("status = 'in_progress'") < src.index("INSERT INTO reconciliation_sessions") < src.index("idem_buat.simpan(")
