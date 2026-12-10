"""KONTRAK GET /api/payroll/summary (payroll_runs.payroll_summary) — bentuk respons dikunci (TESTER 2, 11 Des 2026).
Bentuk = FE PayrollSummary: {totalAmount, totalCount, breakdown:{<status>:{count,amount}}} — camelCase, TANPA pembungkus success/data, angka (bukan teks).
Penjaga hijau-palsu: stub FE yang mengembalikan teks/pembungkus akan menyimpang dari kontrak ini."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace as NS

from app.routers import payroll_runs as PR


class _Conn:
    def __init__(self, rows):
        self.rows, self.fetch_calls = rows, []

    async def execute(self, *a):
        return None

    async def fetch(self, sql, *a):
        self.fetch_calls.append((sql, a)); return self.rows


class _Pool:
    def __init__(self, c): self.c = c
    def acquire(self): return self
    async def __aenter__(self): return self.c
    async def __aexit__(self, *a): return False


def _jalan(rows, monkeypatch, peran=("OWNER", None)):
    c = _Conn(rows)

    async def pool(): return _Pool(c)

    async def pg(conn, ctx): return peran
    monkeypatch.setattr(PR, "get_pool", pool)
    monkeypatch.setattr(PR, "_pg_filter", pg)
    monkeypatch.setattr(PR, "get_user_context", lambda r: {"tenant_id": "t1", "user_id": "u1"})
    return asyncio.run(PR.payroll_summary(NS())), c


def test_bentuk_camelcase_tanpa_pembungkus_angka_bukan_teks(monkeypatch):
    out, _ = _jalan([{"status": "draft", "cnt": 2, "amt": Decimal("100.50")}, {"status": "posted", "cnt": 1, "amt": Decimal("300")}], monkeypatch)
    assert set(out) == {"totalAmount", "totalCount", "breakdown"}            # tanpa success/data
    assert out == {"totalAmount": 400.5, "totalCount": 3, "breakdown": {"draft": {"count": 2, "amount": 100.5}, "posted": {"count": 1, "amount": 300.0}}}
    assert isinstance(out["totalAmount"], float) and isinstance(out["totalCount"], int)
    assert all(isinstance(v["amount"], float) and isinstance(v["count"], int) for v in out["breakdown"].values())


def test_tanpa_run_nol_dan_breakdown_kosong(monkeypatch):
    out, _ = _jalan([], monkeypatch)
    assert out == {"totalAmount": 0, "totalCount": 0, "breakdown": {}}


def test_non_owner_tanpa_pay_group_nol_tanpa_kueri(monkeypatch):
    out, c = _jalan([{"status": "draft", "cnt": 9, "amt": Decimal("1")}], monkeypatch, peran=("PAYROLL_VIEWER", []))
    assert out == {"totalAmount": 0, "totalCount": 0, "breakdown": {}} and c.fetch_calls == []


def test_non_owner_dibatasi_pay_group_dan_tenant_parameter_pertama(monkeypatch):
    _, c = _jalan([], monkeypatch, peran=("PAYROLL_VIEWER", ["g1"]))
    sql, a = c.fetch_calls[0]
    q = " ".join(sql.split())
    assert "e.pay_group_id = ANY($2::uuid[])" in q and "GROUP BY status" in q and a == ("t1", ["g1"])


def test_owner_tanpa_saringan_pay_group(monkeypatch):
    _, c = _jalan([], monkeypatch)
    sql, a = c.fetch_calls[0]
    assert "pay_group_id" not in sql and a == ("t1",)


def test_rute_summary_dideklarasi_sebelum_run_id():
    """'summary' harus lebih dulu dari /{run_id}, kalau tidak jadi 422 (uuid)."""
    jalur = [getattr(r, "path", "") for r in PR.router.routes if "GET" in getattr(r, "methods", set())]
    assert jalur.index(next(p for p in jalur if p.endswith("/summary"))) < jalur.index(next(p for p in jalur if p.endswith("/{run_id}")))
