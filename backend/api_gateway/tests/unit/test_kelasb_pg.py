"""T7 (TESTER 2, 10 Des 2026) — SQL kelas B terhadap Postgres SUNGGUHAN (tabel TEMP berkolom sama dgn produksi, pola test_v2_biaya_pg).
Yang diuji: kasbon_sumber.SQL_KAS_BANK (B6), payroll_thr.SQL_BULAN_LAIN + SQL_BASI (B2, PPh gabungan & pagar urutan terbit).
Lewati bila KELASB_PG_DSN tak diset. Pagar keras: hanya basis `uji_sekali_*` di 127.0.0.1/localhost/pg-sekali-uji; milkydb/produksi DITOLAK. Tak menyentuh data tenant nyata (TEMP)."""
import asyncio
import os
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import kasbon_sumber as K
from app.services import payroll_pph168 as P168
from app.services import payroll_thr as T

DSN = os.environ.get("KELASB_PG_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="KELASB_PG_DSN tak diset (butuh Postgres sekali-pakai)")


def _dsn_aman(dsn: str) -> None:
    from urllib.parse import urlparse
    u = urlparse(dsn)
    db = (u.path or "/").lstrip("/")
    if u.hostname not in ("127.0.0.1", "localhost", "pg-sekali-uji") or not db.startswith("uji_sekali_") or "milkydb" in db:
        raise RuntimeError(f"DITOLAK: harness kelas B hanya untuk basis uji_sekali_* lokal, bukan {u.hostname}/{db}")


SKEMA = """
CREATE TEMP TABLE chart_of_accounts (id uuid PRIMARY KEY, tenant_id text NOT NULL, account_type text, is_cash boolean);
CREATE TEMP TABLE bank_accounts (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL, coa_id uuid, is_active boolean, account_type text);
CREATE TEMP TABLE payroll_runs (id uuid PRIMARY KEY, tenant_id text NOT NULL, payroll_number text, status text, period_start date,
  run_type text NOT NULL DEFAULT 'regular', posted_at timestamptz);
CREATE TEMP TABLE payroll_slip_lines (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), tenant_id text NOT NULL, payroll_id uuid NOT NULL, employee_id uuid NOT NULL,
  amount numeric NOT NULL, component_type text, component_category text, created_at timestamptz NOT NULL DEFAULT now());
CREATE TEMP TABLE payroll_run_employees (payroll_id uuid NOT NULL, employee_id uuid NOT NULL);
CREATE TEMP TABLE tenant_features (tenant_id text, feature text, enabled boolean);
"""


def jalan(coro_fn):
    """Satu koneksi + skema TEMP per uji; semua di satu event loop."""
    async def _main():
        import asyncpg
        _dsn_aman(DSN)
        c = await asyncpg.connect(DSN)
        try:
            await c.execute(SKEMA)
            return await coro_fn(c)
        finally:
            await c.close()
    return asyncio.run(_main())


def _id():
    return uuid.uuid4()


# =============================================================== B6 — SQL_KAS_BANK nyata
async def _kas(c, tenant, akun):
    return await c.fetchval(K.SQL_KAS_BANK, akun, tenant)


def test_akun_is_cash_aset_diterima():
    async def f(c):
        a = _id()
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t1','ASSET',true)", a)
        return await _kas(c, "t1", a)
    assert jalan(f) is True


def test_akun_aset_dengan_rekening_bank_aktif_diterima():
    async def f(c):
        a = _id()
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t1','ASSET',false)", a)
        await c.execute("INSERT INTO bank_accounts (tenant_id, coa_id, is_active, account_type) VALUES ('t1',$1,true,'bank')", a)
        return await _kas(c, "t1", a)
    assert jalan(f) is True


def test_rekening_bank_nonaktif_ditolak():
    async def f(c):
        a = _id()
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t1','ASSET',false)", a)
        await c.execute("INSERT INTO bank_accounts (tenant_id, coa_id, is_active, account_type) VALUES ('t1',$1,false,'bank')", a)
        return await _kas(c, "t1", a)
    assert jalan(f) is False


def test_kartu_kredit_ditolak_walau_aset_dan_aktif():
    async def f(c):
        a = _id()
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t1','ASSET',false)", a)
        await c.execute("INSERT INTO bank_accounts (tenant_id, coa_id, is_active, account_type) VALUES ('t1',$1,true,'credit_card')", a)
        return await _kas(c, "t1", a)
    assert jalan(f) is False


def test_aset_bukan_kas_tanpa_rekening_ditolak_dan_is_cash_null_bukan_kas():
    async def f(c):
        a, b = _id(), _id()
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t1','ASSET',false)", a)       # mis. Piutang
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t1','ASSET',NULL)", b)        # is_cash NULL ≠ TRUE
        return await _kas(c, "t1", a), await _kas(c, "t1", b)
    assert jalan(f) == (False, False)


def test_bukan_aset_ditolak_walau_is_cash_atau_bank():
    async def f(c):
        a = _id()
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t1','LIABILITY',true)", a)
        await c.execute("INSERT INTO bank_accounts (tenant_id, coa_id, is_active, account_type) VALUES ('t1',$1,true,'bank')", a)
        return await _kas(c, "t1", a)
    assert jalan(f) is False


def test_akun_tenant_lain_ditolak_dan_rekening_tenant_lain_tak_menolong():
    async def f(c):
        a, b = _id(), _id()
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t2','ASSET',true)", a)           # kas milik t2
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t1','ASSET',false)", b)           # akun t1 bukan kas
        await c.execute("INSERT INTO bank_accounts (tenant_id, coa_id, is_active, account_type) VALUES ('t2',$1,true,'bank')", b)   # rekening 't2' menunjuk akun t1
        return await _kas(c, "t1", a), await _kas(c, "t1", b)
    assert jalan(f) == (False, False)


def test_akun_tak_ada_ditolak():
    assert jalan(lambda c: _kas(c, "t1", _id())) is False


def test_flag_dari_tenant_features_per_tenant_dan_enabled():
    async def f(c):
        await c.execute("INSERT INTO tenant_features VALUES ('t1', $1, true), ('t2', $1, false), ('t3', 'lain', true)", K.FLAG)
        a = _id()
        await c.execute("INSERT INTO chart_of_accounts VALUES ($1,'t1','ASSET',false)", a)   # BUKAN kas
        return [await K.ditolak(c, t, a) for t in ("t1", "t2", "t3", "t4")]
    # hanya t1 (flag nyala) yang menolak akun bukan-kas; t2 (enabled=false), t3 (flag lain), t4 (tak ada baris) = tak ada pemeriksaan
    assert jalan(f) == [True, False, False, False]


# =============================================================== B2 — SQL_BULAN_LAIN nyata
EMP, EMP2 = _id(), _id()


async def _run(c, tenant, status, mulai, jenis="regular", nomor="PAY-X", posted_at=None):
    rid = _id()
    await c.execute("INSERT INTO payroll_runs VALUES ($1,$2,$3,$4,$5,$6,$7)", rid, tenant, nomor, status, mulai, jenis, posted_at)
    return rid


async def _slip(c, tenant, rid, emp, jumlah, tipe, kat, dibuat=None):
    await c.execute("INSERT INTO payroll_slip_lines (tenant_id, payroll_id, employee_id, amount, component_type, component_category, created_at) "
                    "VALUES ($1,$2,$3,$4,$5,$6, COALESCE($7, now()))", tenant, rid, emp, jumlah, tipe, kat, dibuat)


async def _lain(c, tenant, emp, tahun, bulan, jenis=("regular", "thr", "bonus")):
    r = await c.fetchrow(T.SQL_BULAN_LAIN, tenant, str(emp), tahun, bulan, list(P168.PREMI_BRUTO), list(jenis))
    return r["bruto"], r["pph21"]


def test_bulan_lain_menjumlah_earning_premi_dan_pph_hanya_terbit_bulan_tenant_karyawan_sama():
    async def f(c):
        r1 = await _run(c, "t1", "posted", date(2027, 3, 1), "regular")
        await _slip(c, "t1", r1, EMP, 5000000, "earning", "basic")
        await _slip(c, "t1", r1, EMP, 100000, "employer_cost", "bpjs_jkk")            # premi dihitung bruto
        await _slip(c, "t1", r1, EMP, 300000, "deduction", "bpjs_tk")                 # potongan BUKAN bruto
        await _slip(c, "t1", r1, EMP, 45243, "deduction", "pph21")
        await _slip(c, "t1", r1, EMP, 9000, "employer_cost", "pph21_employer")        # pph ditanggung ikut kolom pph21
        r2 = await _run(c, "t1", "draft", date(2027, 3, 1), "thr")                    # BUKAN terbit
        await _slip(c, "t1", r2, EMP, 7777777, "earning", "thr")
        r3 = await _run(c, "t1", "posted", date(2027, 2, 1), "regular")               # bulan lain
        await _slip(c, "t1", r3, EMP, 8888888, "earning", "basic")
        r4 = await _run(c, "t2", "posted", date(2027, 3, 1), "regular")               # tenant lain
        await _slip(c, "t2", r4, EMP, 6666666, "earning", "basic")
        r5 = await _run(c, "t1", "posted", date(2027, 3, 1), "regular")               # karyawan lain
        await _slip(c, "t1", r5, EMP2, 5555555, "earning", "basic")
        r6 = await _run(c, "t1", "posted", date(2026, 3, 1), "regular")               # tahun lain
        await _slip(c, "t1", r6, EMP, 4444444, "earning", "basic")
        return await _lain(c, "t1", EMP, 2027, 3)
    assert jalan(f) == (5100000, 54243)


def test_bulan_lain_menyaring_jenis_run():
    async def f(c):
        r1 = await _run(c, "t1", "posted", date(2027, 3, 1), "regular")
        await _slip(c, "t1", r1, EMP, 5000000, "earning", "basic")
        r2 = await _run(c, "t1", "posted", date(2027, 3, 1), "thr")
        await _slip(c, "t1", r2, EMP, 6000000, "earning", "thr")
        return (await _lain(c, "t1", EMP, 2027, 3, ("regular",)), await _lain(c, "t1", EMP, 2027, 3, ("thr",)),
                await _lain(c, "t1", EMP, 2027, 3, ("regular", "thr", "bonus")), await _lain(c, "t1", EMP, 2027, 3, ("bonus",)))
    assert jalan(f) == ((5000000, 0), (6000000, 0), (11000000, 0), (0, 0))


# =============================================================== B2 — SQL_BASI nyata (pagar urutan terbit)
T0 = datetime(2027, 3, 10, 9, 0, tzinfo=timezone.utc)


async def _skenario(c, *, o_status="posted", o_jenis="thr", r_jenis="regular", o_mulai=date(2027, 3, 1), o_tenant="t1",
                    sama_karyawan=True, o_posted=T0 + timedelta(hours=2), o_nomor="PAY-THR"):
    """Run R (dihitung pada T0, belum terbit) vs run O lain yang terbit pada o_posted."""
    r = await _run(c, "t1", "calculated", date(2027, 3, 1), r_jenis, "PAY-R")
    await _slip(c, "t1", r, EMP, 5000000, "earning", "basic", dibuat=T0)
    await c.execute("INSERT INTO payroll_run_employees VALUES ($1,$2)", r, EMP)
    o = await _run(c, o_tenant, o_status, o_mulai, o_jenis, o_nomor, o_posted)
    await c.execute("INSERT INTO payroll_run_employees VALUES ($1,$2)", o, EMP if sama_karyawan else EMP2)
    return r


async def _basi(c, r):
    return await T.run_pendahulu(c, "t1", r)


def test_basi_bila_thr_terbit_sesudah_hitungan_karyawan_sama_bulan_sama():
    async def f(c):
        return await _basi(c, await _skenario(c))
    assert jalan(f) == "PAY-THR"


def test_basi_dua_arah_gaji_terbit_sesudah_run_thr_dihitung():
    async def f(c):
        return await _basi(c, await _skenario(c, r_jenis="thr", o_jenis="regular", o_nomor="PAY-GAJI"))
    assert jalan(f) == "PAY-GAJI"


@pytest.mark.parametrize("kasus,kw", [
    ("dua reguler tak saling membasikan", dict(o_jenis="regular", r_jenis="regular")),
    ("run lain belum terbit (draft)", dict(o_status="draft", o_posted=None)),
    ("run lain terbit SEBELUM hitungan", dict(o_posted=T0 - timedelta(hours=1))),
    ("bulan berbeda", dict(o_mulai=date(2027, 4, 1))),
    ("karyawan berbeda", dict(sama_karyawan=False)),
    ("tenant lain", dict(o_tenant="t2")),
    ("run lain di-void", dict(o_status="void")),
])
def test_tidak_basi(kasus, kw):
    async def f(c):
        return await _basi(c, await _skenario(c, **kw))
    assert jalan(f) is None, kasus


def test_basi_memilih_yang_terbit_terakhir():
    async def f(c):
        r = await _skenario(c, o_nomor="PAY-THR-1")
        o2 = await _run(c, "t1", "posted", date(2027, 3, 1), "bonus", "PAY-BONUS-2", T0 + timedelta(hours=5))
        await c.execute("INSERT INTO payroll_run_employees VALUES ($1,$2)", o2, EMP)
        return await _basi(c, r)
    assert jalan(f) == "PAY-BONUS-2"
