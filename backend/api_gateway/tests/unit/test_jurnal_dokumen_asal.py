"""Alasan tak bisa balik berbahasa manusia + dokumen_asal (tiket MASTER 6 Des). SQL diuji nyata di PG."""
import asyncio
import inspect
import re

import pytest

from app.routers import journals as R
from app.services import jurnal_daftar as JD


def _j(**o):
    return {"status": "POSTED", "reversed_by_id": None, "reversal_of_id": None, "source_type": "PAYROLL_PAYMENT", **o}


def test_kalimat_contoh_master():
    assert JD.alasan_tak_bisa_balik(_j(dokumen_asal={"nomor": "PAY-2026-09-027"})) == "Jurnal pembayaran gaji PAY-2026-09-027 — batalkan lewat Penggajian."


@pytest.mark.parametrize("st", sorted({t for n, _ in JD._PANDUAN for t in n}) + ["JENIS_BARU_ANEH"])
def test_tanpa_kode_mentah_dan_rute_api(st):
    a = JD.alasan_tak_bisa_balik(_j(source_type=st))
    assert not re.search(r"[A-Z]{3,}_|/api/|POST ", a.replace("BPJS", "").replace("PPh", "")) and st not in a and a.endswith(".")


class C:
    def __init__(self, r):
        self.r, self.a = r, None

    async def fetchrow(self, sql, *a):
        self.a = (sql, a)
        return self.r


def test_dokumen_asal_bentuk_dan_tenant():
    c = C({"id": "r1", "nomor": "PAY-2026-09-027"})
    assert asyncio.run(JD.dokumen_asal(c, "t", "PAYROLL_PAYMENT", "p1")) == {"jenis": "penggajian", "id": "r1", "nomor": "PAY-2026-09-027", "url": "/gaji/daftar/r1"}
    assert c.a[1] == ("p1", "t")
    assert all("tenant_id = $2" in v[1] for v in JD._ASAL.values())


def test_dokumen_asal_none():
    assert asyncio.run(JD.dokumen_asal(C(None), "t", "EXPENSE", "x")) is None
    assert asyncio.run(JD.dokumen_asal(C({"id": 1, "nomor": "n"}), "t", "MANUAL", "x")) is None
    assert asyncio.run(JD.dokumen_asal(C(None), "t", "EXPENSE", None)) is None


def test_kabel_router():
    assert inspect.getsource(R.get_journal).count("dokumen_asal") >= 3
    src = inspect.getsource(R.reverse_journal)
    assert src.count('"dokumen_asal": asal') == 2 and "je.source_type, je.source_id," in src  # tanpa kolom ini balik = 500
