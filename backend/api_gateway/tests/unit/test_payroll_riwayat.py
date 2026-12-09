"""Riwayat penggajian: urut waktu, alasan tampil, pembayaran ikut; izin = GET run; flag dulu; tanpa tulisan."""
import inspect
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.middleware.permission_middleware import izin_untuk_jalur
from app.routers import payroll_runs as PR
from app.services import gaji_riwayat as GR

T = lambda h: datetime(2026, 12, 1, h, tzinfo=timezone.utc)
U = uuid.uuid4()


def _run(**o):
    d = {f"{a}_{s}": None for a in ("created", "submitted", "approved", "rejected", "posted", "voided") for s in ("at", "by")}
    return {**d, "rejection_reason": None, "void_reason": None, **o}


def test_urut_dan_alasan():
    run = _run(created_at=T(1), created_by=U, posted_at=T(3), posted_by=U)
    bayar = [{"payment_type": "salary", "amount": 1500000, "created_at": T(2), "created_by": U, "posted_at": None, "posted_by": None,
              "voided_at": T(4), "voided_by": None, "void_reason": "salah rekening"}]
    k = GR.susun(GR.kejadian(run, bayar), {str(U): "Anton"}, ZoneInfo("Asia/Jakarta"))
    assert [x["aksi"] for x in k] == ["dibuat", "bayar_dibuat", "terbit", "bayar_batal"]
    assert k[0]["oleh_text"] == "Anton" and k[-1]["oleh_text"] == "pengguna" and k[-1]["ringkas"] == "gaji Rp 1.500.000 — salah rekening"


def test_izin_flag_cakupan_baca_saja():
    assert izin_untuk_jalur(f"/api/payroll/{U}/history", "GET") == izin_untuk_jalur(f"/api/payroll/{U}", "GET") == ("payroll", "R")
    s = inspect.getsource(PR.riwayat_payroll_run)
    assert s.index("GR.FLAG") < s.index("run_dalam_cakupan(") < s.index("GR.SQL_RUN")
    assert all("tenant_id = $2" in q for q in (GR.SQL_RUN, GR.SQL_BAYAR))
