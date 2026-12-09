"""B3 lampiran penggajian + pembayaran gaji: rute pabrik, flag gelap, pagar pay-group, migrasi V537 (hanya menambah dua nilai)."""
import asyncio
import pathlib

import pytest
from fastapi import HTTPException

from app.routers import lampiran_induk as LI

MIG = pathlib.Path(__file__).resolve().parents[3] / "migrations"


def test_dua_router_empat_rute_dan_spesifikasi():
    assert len(LI.router_gaji_run.routes) == 4 and len(LI.router_gaji_bayar.routes) == 4
    assert (LI.SPEC_GAJI_RUN.entitas, LI.SPEC_GAJI_RUN.tabel) == ("payroll_run", "payroll_runs")
    assert (LI.SPEC_GAJI_BAYAR.entitas, LI.SPEC_GAJI_BAYAR.tabel) == ("payroll_payment", "payroll_payments")
    assert LI.SPEC_GAJI_RUN.pra_cek and LI.SPEC_GAJI_RUN.pra_cek_dok and LI.SPEC_GAJI_BAYAR.pra_cek_dok


class _C:
    def __init__(self, flag):
        self.flag = flag

    async def fetchval(self, sql, *a):
        assert a[1] == LI.FLAG_GAJI_LAMPIRAN
        return self.flag


def test_flag_mati_404_nyala_lolos():
    with pytest.raises(HTTPException) as e:
        asyncio.run(LI._flag_gaji_lampiran(_C(False), "t1"))
    assert e.value.status_code == 404
    asyncio.run(LI._flag_gaji_lampiran(_C(True), "t1"))


def test_migrasi_hanya_menambah_dua_nilai_dan_rollback_menolak_bila_terpakai():
    naik = (MIG / "V537__chk_da_entity_gaji.sql").read_text()
    turun = (MIG / "V537__chk_da_entity_gaji_ROLLBACK.sql").read_text()
    assert "'payroll_run'" in naik and "'payroll_payment'" in naik and "'employee_advance'" in naik and "'mutasi_bank_impor'" in naik
    assert "payroll_run" not in turun.split("ADD CONSTRAINT")[1] and "RAISE EXCEPTION" in turun
    assert "DELETE FROM schema_migrations" in turun


def test_daftar_penggajian_memuat_run_type():
    """B2/B3: FE perlu menandai THR/bonus di daftar (detail = SELECT * sudah memuatnya)."""
    import inspect
    from app.routers import payroll_runs as PR
    assert "created_at, run_type" in inspect.getsource(PR.list_payroll_runs)
    assert 'SELECT * FROM payroll_runs WHERE id = $1' in inspect.getsource(PR.get_payroll_run)
