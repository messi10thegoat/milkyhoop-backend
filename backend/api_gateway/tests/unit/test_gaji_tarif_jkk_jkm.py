"""B5 (flag gelap gaji_tarif_jkk_jkm_v1): JKK/JKM dari pengaturan bpjs_config menimpa angka tetap; flag MATI / baris kosong = angka tetap IDENTIK (semua level JKK + JKM)."""
import asyncio
import inspect
from decimal import Decimal as D

import pytest

from app.routers import payroll_runs as PR
from app.services import payroll_calc as PC

TETAP = {1: D("0.0024"), 2: D("0.0054"), 3: D("0.0089"), 4: D("0.0127"), 5: D("0.0174")}


@pytest.mark.parametrize("level", [1, 2, 3, 4, 5])
def test_flag_mati_jkk_persis_tabel_tetap_walau_ada_baris_pengaturan(level):
    cfg = {"jkk": {"employer_rate": D("9.99")}, "jkm": {"employer_rate": D("9.99")}}        # flag MATI: tanpa penanda -> pengaturan diabaikan
    assert PC.tarif_jkk(cfg, level, D("0.0024")) == TETAP[level]
    assert PC.tarif_jkm(cfg) == D("0.0030")
    assert PC.tarif_jkk({}, level, D("0.0024")) == TETAP[level] and PC.tarif_jkm({}) == D("0.0030")


@pytest.mark.parametrize("level", [1, 2, 3, 4, 5])
def test_flag_nyala_tanpa_baris_pengaturan_tetap_angka_lama(level):
    cfg = {PC.PAKAI_TARIF: True}
    assert PC.tarif_jkk(cfg, level, D("0.0024")) == TETAP[level] and PC.tarif_jkm(cfg) == D("0.0030")
    assert PC.tarif_jkk({PC.PAKAI_TARIF: True, "jkk": {"employer_rate": None}}, level, D("0.0024")) == TETAP[level]


@pytest.mark.parametrize("level", [1, 3, 5])
def test_flag_nyala_baris_jkk_jkm_menimpa(level):
    cfg = {PC.PAKAI_TARIF: True, "jkk": {"employer_rate": D("0.50")}, "jkm": {"employer_rate": D("0.45")}}
    assert PC.tarif_jkk(cfg, level, D("0.0024")) == D("0.0050") and PC.tarif_jkm(cfg) == D("0.0045")


def test_nol_persen_eksplisit_sah_menimpa():
    cfg = {PC.PAKAI_TARIF: True, "jkk": {"employer_rate": D("0")}}
    assert PC.tarif_jkk(cfg, 3, D("0.0024")) == D("0")


def test_flag_dibaca_dari_tenant_features_dan_kabel_di_hitung():
    class C:
        async def fetchval(self, sql, tid, f):
            assert f == "gaji_tarif_jkk_jkm_v1" and "tenant_features" in sql and "enabled" in sql
            return True
    assert asyncio.run(PC.tarif_jkk_jkm_aktif(C(), "t1")) is True
    src = inspect.getsource(PR.calculate_payroll)
    assert src.index("get_bpjs_config(") < src.index("tarif_jkk_jkm_aktif(") < src.index("bpjs_cfg[_PC.PAKAI_TARIF] = True")
    calc = inspect.getsource(PC.calculate_employee_slip)
    assert "tarif_jkk(bpjs_cfg" in calc and "tarif_jkm(bpjs_cfg)" in calc and 'Decimal("0.0030")' not in calc


def test_jumlah_angka_flag_mati_identik_rumus_lama():
    gross = D("10000000")
    for level, r in TETAP.items():
        assert PC.round2(gross * PC.tarif_jkk({}, level, D("0.0024"))) == PC.round2(gross * r)
    assert PC.round2(gross * PC.tarif_jkm({})) == D("30000.00")
