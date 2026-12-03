"""BG-3 + BG-5: validasi gaji di balik flag gelap gaji_validasi_v1 (mati = perilaku lama). Tiruan koneksi TIDAK mengevaluasi SQL:
kebenaran SQL dikunci tes teks + uji nyata PG (scripts/ops/uji-nyata-gaji-bg35.py)."""
import asyncio
import pathlib
from datetime import date

import pytest

from app.services import payroll_validasi as V
from app.services.galat_berkode import GalatBerkode

T = "uji-tenant"
APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def run(c):
    return asyncio.run(c)


class Conn:
    def __init__(self, flag=True, kode_pph=True, terakhir=None, ter=True):
        self.flag, self.kode_pph, self.terakhir, self.ter, self.sqls = flag, kode_pph, terakhir, ter, []

    async def fetchval(self, sql, *a):
        self.sqls.append(sql)
        return {V.SQL_FLAG: self.flag, V.SQL_TERBIT_TERAKHIR: self.terakhir, V.SQL_TER_ADA: self.ter}[sql]

    async def fetchrow(self, sql, *a):
        self.sqls.append(sql)
        assert sql == V.SQL_KODE_PPH and a == (T,)
        return {"id": 1} if self.kode_pph else None


def ok(**o):
    return {"component": "kes", "employer_rate": 4, "employee_rate": 1, "ceiling_amount": 12000000, "effective_date": "2026-12-01", **o}


def test_flag_hanya_baca_flag_dan_default_mati():
    c = Conn(flag=None)
    assert run(V.aktif(c, T)) is False and c.sqls == [V.SQL_FLAG]
    assert run(V.aktif(Conn(flag=True), T)) is True


def test_tanpa_kode_pph_galat_berkode_dan_ada_kode_lolos():
    with pytest.raises(GalatBerkode) as e:
        run(V.tolak_bila_tanpa_kode_pph(Conn(kode_pph=False), T))
    assert e.value.status_code == 422 and e.value.code == "KODE_PAJAK_PPH21_TIDAK_ADA" and "PPh 21" in e.value.detail
    run(V.tolak_bila_tanpa_kode_pph(Conn(kode_pph=True), T))


def test_bpjs_sah_lolos_termasuk_plafon_nol_dan_kosong():
    assert V.periksa_bpjs([ok(), ok(component="JHT", ceiling_amount=None), ok(component="jp", ceiling_amount=0), ok(component="jkk", employer_rate="0.24")]) == []


@pytest.mark.parametrize("o,kata", [({"component": "xyz"}, "komponen"), ({"employee_rate": -1}, "tarif karyawan"), ({"employer_rate": 101}, "tarif perusahaan"),
                                     ({"employee_rate": "abc"}, "tarif karyawan"), ({"ceiling_amount": -5}, "plafon"), ({"effective_date": "bukan"}, "tanggal efektif"),
                                     ({"effective_date": None}, "tanggal efektif")])
def test_bpjs_tak_sah_menyebut_baris_dan_sebab(o, kata):
    out = V.periksa_bpjs([ok(), ok(**o)])
    assert out and all(m.startswith("Baris 2") for m in out) and any(kata in m for m in out)


def test_bpjs_daftar_kosong_ditolak():
    assert V.periksa_bpjs([]) == ["Daftar konfigurasi BPJS kosong."]


def test_validasi_bpjs_skema_dulu_lalu_efektif_mundur():
    with pytest.raises(GalatBerkode) as e:
        run(V.validasi_bpjs(Conn(), T, [ok(employee_rate=-3)]))
    assert e.value.code == "BPJS_TIDAK_VALID" and e.value.status_code == 422
    c = Conn(terakhir=date(2026, 11, 30))
    with pytest.raises(GalatBerkode) as e:
        run(V.validasi_bpjs(c, T, [ok(effective_date="2026-11-30")]))     # sama dengan akhir periode terbit = mundur
    assert e.value.code == "BPJS_EFEKTIF_MUNDUR" and "2026-11-30" in e.value.detail
    run(V.validasi_bpjs(c, T, [ok(effective_date="2026-12-01")]))        # sesudah periode terbit = sah
    run(V.validasi_bpjs(Conn(terakhir=None), T, [ok(effective_date="2020-01-01")]))   # belum ada run terbit = bebas


def test_ter_kosong_galat_berkode_dan_ada_lolos():
    with pytest.raises(GalatBerkode) as e:
        run(V.tolak_bila_ter_kosong(Conn(ter=False), 2031))
    assert e.value.code == "TER_TAHUN_KOSONG" and "2031" in e.value.detail
    run(V.tolak_bila_ter_kosong(Conn(ter=True), 2026))


def test_sql_kunci_tenant_dan_status():
    assert "tenant_id = $1" in V.SQL_VOID_CATATAN and "document_type = 'PAYROLL'" in V.SQL_VOID_CATATAN and "document_id = $2" in V.SQL_VOID_CATATAN
    assert "status <> 'void'" in V.SQL_VOID_CATATAN and "SET status = 'void'" in V.SQL_VOID_CATATAN
    assert "tenant_id = $1" in V.SQL_KODE_PPH and "tax_type = 'pph21'" in V.SQL_KODE_PPH and "is_active = true" in V.SQL_KODE_PPH
    assert "status = 'posted'" in V.SQL_TERBIT_TERAKHIR and "tenant_id = $1" in V.SQL_TERBIT_TERAKHIR
    assert "effective_year = $1" in V.SQL_TER_ADA


def test_kabel_router_dan_calc():
    r = (APP / "routers" / "payroll_runs.py").read_text()
    assert "ter_year=period_start.year if bg35 else None" in r and "bg35 = await VAL.aktif(conn, ctx[\"tenant_id\"])" in r
    assert "if pph_slips and await VAL.aktif(conn, ctx[\"tenant_id\"]):" in r and "await VAL.tolak_bila_tanpa_kode_pph(conn, ctx[\"tenant_id\"])" in r
    assert r.index("await VAL.tolak_bila_tanpa_kode_pph") < r.index("for ps in pph_slips:")                # sebelum catatan ditulis
    v = r[r.index("async def void_payroll"):]
    assert "await conn.execute(VAL.SQL_VOID_CATATAN, ctx[\"tenant_id\"], run_id)" in v and v.index("pg_advisory_xact_lock") < v.index("VAL.SQL_VOID_CATATAN")
    c = (APP / "routers" / "payroll_config.py").read_text()
    assert "await VAL.validasi_bpjs(conn, ctx[\"tenant_id\"], body.configs)" in c and c.index("VAL.validasi_bpjs") < c.index("INSERT INTO bpjs_config")
    k = (APP / "services" / "payroll_calc.py").read_text()
    assert "await tolak_bila_ter_kosong(conn, ter_year)" in k and "**({\"year\": ter_year} if ter_year is not None else {})" in k
    assert "ter_year: Optional[int] = None" in k                                                           # None = perilaku lama (2024 tetap)
