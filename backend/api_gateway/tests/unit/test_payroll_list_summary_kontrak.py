"""KONTRAK GET /api/payroll (list_payroll_runs) — summary.total_net_salary (BE 13178c2c7; TESTER 2, 11 Des 2026).
Dikunci: bentuk {"label","total_net_salary"(STRING)}; SQL memakai `where` yang SAMA dgn daftar (status/tahun/pay-group) + `status <> 'voided'` (draf ikut); Σ atas SEMUA halaman (tanpa LIMIT/OFFSET);
Decimal → string (bukan float); non-OWNER tanpa pay-group → summary '0'. Belum dijalankan di Mac (tanpa pytest) — jalankan di server/cloud."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace as NS

from app.routers import payroll_runs as PR


class _Conn:
    def __init__(self, jumlah, total=7, rows=()):
        self.jumlah, self.total, self.rows, self.sql = jumlah, total, list(rows), []

    async def execute(self, *a):
        return None

    async def fetchval(self, sql, *a):
        self.sql.append((" ".join(sql.split()), a))
        return self.total if "COUNT(*)" in sql else self.jumlah

    async def fetch(self, sql, *a):
        self.sql.append((" ".join(sql.split()), a)); return self.rows


class _Pool:
    def __init__(self, c): self.c = c
    def acquire(self): return self
    async def __aenter__(self): return self.c
    async def __aexit__(self, *a): return False


def _jalan(c, monkeypatch, peran=("OWNER", None), **kw):
    async def pool(): return _Pool(c)

    async def pg(conn, ctx): return peran

    async def sb(conn, tid, pairs): return {}
    monkeypatch.setattr(PR, "get_pool", pool)
    monkeypatch.setattr(PR, "_pg_filter", pg)
    monkeypatch.setattr(PR, "peta_status_bayar", sb)
    monkeypatch.setattr(PR, "get_user_context", lambda r: {"tenant_id": "t1", "user_id": "u1"})
    args = dict(status=None, year=None, page=1, page_size=50)
    args.update(kw)
    return asyncio.run(PR.list_payroll_runs(NS(), **args))


def _sql_sum(c):
    return next(s for s in c.sql if s[0].startswith("SELECT COALESCE(SUM(total_net_salary)"))


def test_summary_string_desimal_bukan_float(monkeypatch):
    c = _Conn(Decimal("1500000.50"))
    out = _jalan(c, monkeypatch)
    assert out["summary"] == {"label": "Total gaji bersih", "total_net_salary": "1500000.50"}
    assert isinstance(out["summary"]["total_net_salary"], str)


def test_tanpa_run_nol(monkeypatch):
    out = _jalan(_Conn(Decimal("0")), monkeypatch)
    assert out["summary"]["total_net_salary"] == "0" and out["total"] == 7


def test_sql_sum_voided_tak_ikut_draf_ikut_tanpa_paging(monkeypatch):
    c = _Conn(Decimal("1"))
    _jalan(c, monkeypatch)
    q, a = _sql_sum(c)
    assert "status <> 'voided'" in q and "LIMIT" not in q.upper() and "OFFSET" not in q.upper()
    assert "'draft'" not in q            # draf tak disaring keluar


def test_sql_sum_where_sama_dengan_count_daftar_status_tahun(monkeypatch):
    c = _Conn(Decimal("1"))
    _jalan(c, monkeypatch, status="posted", year=2026)
    q, a = _sql_sum(c)
    cnt = next(s for s in c.sql if "COUNT(*)" in s[0])
    where_sum = q.split("WHERE", 1)[1].replace(" AND status <> 'voided'", "")
    assert where_sum.strip() == cnt[0].split("WHERE", 1)[1].strip()
    assert a == cnt[1] == ("t1", "posted", 2026)


def test_sql_sum_pay_group_sama_dengan_daftar(monkeypatch):
    c = _Conn(Decimal("1"))
    _jalan(c, monkeypatch, peran=("PAYROLL_VIEWER", ["g1"]))
    q, a = _sql_sum(c)
    assert "e.pay_group_id = ANY($2::uuid[])" in q and a == ("t1", ["g1"])


def test_non_owner_tanpa_pay_group_summary_nol_tanpa_kueri_sum(monkeypatch):
    c = _Conn(Decimal("9"))
    out = _jalan(c, monkeypatch, peran=("PAYROLL_VIEWER", []))
    assert out == {"success": True, "data": [], "total": 0, "page": 1, "summary": {"label": "Total gaji bersih", "total_net_salary": "0"}} and c.sql == []


def test_filter_status_voided_eksplisit_menjumlah_nol(monkeypatch):
    """Daftar status=voided menampilkan baris BATAL, tetapi Σ 'Total gaji bersih' sengaja tak memuatnya → status='voided' AND status<>'voided' = 0. Dikunci agar perubahan disengaja."""
    c = _Conn(Decimal("0"))
    _jalan(c, monkeypatch, status="voided")
    q, a = _sql_sum(c)
    assert "status = $2" in q and "status <> 'voided'" in q and a == ("t1", "voided")
