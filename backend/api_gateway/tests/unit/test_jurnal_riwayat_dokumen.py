"""BUG-526 bagian baca (5 Des 2026): GET /journals/{id} + reversed_at/reversal_reason; /history & /documents. BACA SAJA."""
import asyncio
import inspect
import os
import pathlib
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal as D

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from app.services import jurnal_riwayat as JRW

T, J = "t-uji", uuid.uuid4()
WAKTU = datetime(2026, 12, 5, tzinfo=timezone.utc)


class KB:
    def __init__(self, row): self.row, self.sql = row, []
    async def fetchrow(self, sql, *a):
        self.sql.append(sql)
        assert sql == JRW.SQL_JURNAL and a == (J, T)
        return self.row
    async def fetch(self, sql, *a):
        self.sql.append(sql); return []
    async def fetchval(self, sql, *a):
        return None


def jurnal(**k):
    d = {x: None for x in ("source_id", "reversed_at", "reversed_by_id", "reversal_of_id", "reversal_reason", "pembalik_nomor", "pembalik_tanggal", "pembalik_total",
                           "pembalik_oleh", "pembalik_alasan", "asal_nomor", "asal_tanggal", "asal_total", "created_by", "created_at")}
    d.update(id=J, journal_number="JV-1", journal_date=date(2026, 11, 1), description="x", status="POSTED", source_type="MANUAL", total_debit=D(700))
    d.update(k)
    return d


def dibalik():
    return jurnal(created_at=WAKTU, reversed_by_id=uuid.uuid4(), reversed_at=WAKTU, pembalik_nomor="JV-2", pembalik_tanggal=date(2026, 11, 2), pembalik_total=D(700),
                  pembalik_alasan="salah akun")


def test_dokumen_jurnal_pembalik_dan_asal():
    r = asyncio.run(JRW.dokumen(KB(dibalik()), T, J))
    assert [g["key"] for g in r["groups"]] == ["jurnal", "pembalik"] and r["anchor"]["number"] == "JV-1" and r["groups"][1]["docs"][0]["number"] == "JV-2"
    r = asyncio.run(JRW.dokumen(KB(jurnal(reversal_of_id=uuid.uuid4(), asal_nomor="JV-0", asal_total=D(700), asal_tanggal=date(2026, 10, 1))), T, J))
    assert [g["key"] for g in r["groups"]] == ["jurnal", "asal"]


def test_riwayat_memuat_alasan_balik():
    r = asyncio.run(JRW.riwayat(KB(dibalik()), T, J))
    assert {e["jenis"] for e in r["events"]} == {"JURNAL_DIBUAT", "JURNAL_DIBALIK"}
    assert "salah akun" in next(e for e in r["events"] if e["jenis"] == "JURNAL_DIBALIK")["ringkas"]


def test_asing_none_dan_semua_sql_baca_bersaring_tenant():
    assert asyncio.run(JRW.dokumen(KB(None), T, J)) is None and asyncio.run(JRW.riwayat(KB(None), T, J)) is None
    assert "je.id = $1 AND je.tenant_id = $2" in JRW.SQL_JURNAL and "rb.tenant_id = je.tenant_id" in JRW.SQL_JURNAL and "ro.tenant_id = je.tenant_id" in JRW.SQL_JURNAL
    src = inspect.getsource(JRW)
    assert not any(k in src for k in ("INSERT ", "UPDATE ", "DELETE "))


def test_rute_baca_izin_salinan_dan_detail_membawa_medan():
    from app.routers import journals as RJ
    rute = {(m, r.path) for r in RJ.router.routes for m in r.methods}
    assert {("GET", "/{journal_id}/history"), ("GET", "/{journal_id}/documents")} <= rute and ("PUT", "/{journal_id}") not in rute
    pm = (pathlib.Path(JRW.__file__).resolve().parents[1] / "middleware" / "permission_middleware.py").read_text()
    assert '(r"^/api/journals/[^/]+/(history|documents)$", ["GET"], "journal", "R")' in pm
    s = inspect.getsource(RJ.get_journal)
    assert 'reversed_at=je_row.get("reversed_at") if je_row["reversed_by_id"] else None' in s and 'reversal_reason=je_row.get("alasan_pembalik") or je_row.get("reversal_reason")' in s
    assert "rb.reversal_reason AS alasan_pembalik" in s
