"""Penjaga CHECK asisten_aksi_peristiwa_check (MASTER 1 Des, blocker Setuju LIVE): daftar sah = migrasi V465 = pg_constraint (bila DB ada);
SEMUA string peristiwa yang ditulis kode app/milkybook ⊆ daftar itu; penulis palsu menolak nilai di luar daftar."""
import ast
import os
import re
from pathlib import Path

import pytest

from app.milkybook.inti.audit import PERISTIWA_SAH, AuditMemori, BarisAudit, PelanggaranCheck

AKAR = Path(__file__).resolve().parents[2]          # backend/api_gateway
MIG = AKAR.parent / "migrations" / "V465__asisten_aksi.sql"


def _dari_migrasi():
    sql = MIG.read_text()
    m = re.search(r"peristiwa\s+TEXT\s+NOT NULL CHECK \(peristiwa IN\s*\(([^)]*)\)\)", sql)
    assert m, "CHECK peristiwa tak ditemukan di V465"
    return frozenset(re.findall(r"'([a-z_]+)'", m.group(1)))


def test_daftar_sah_sama_dengan_migrasi_v465():
    assert PERISTIWA_SAH == _dari_migrasi()


def _peristiwa_ditulis_kode():
    hasil = []
    for f in (AKAR / "app" / "milkybook").rglob("*.py"):
        pohon = ast.parse(f.read_text())
        for n in ast.walk(pohon):
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == "BarisAudit":
                arg = n.args[3] if len(n.args) > 3 else next((k.value for k in n.keywords if k.arg == "peristiwa"), None)
                assert isinstance(arg, ast.Constant), f"{f}:{n.lineno} peristiwa bukan literal (tak bisa diperiksa)"
                hasil.append((f"{f.name}:{n.lineno}", arg.value))
    return hasil


def test_semua_peristiwa_yang_ditulis_kode_sah():
    ditulis = _peristiwa_ditulis_kode()
    assert len(ditulis) >= 10                                  # pemindai benar-benar menemukan panggilan
    salah = [(w, p) for w, p in ditulis if p not in PERISTIWA_SAH]
    assert salah == []


@pytest.mark.asyncio
async def test_penulis_palsu_menolak_nilai_di_luar_check():
    a = AuditMemori()
    for p in ("kartu_disetujui", "lampiran", "lampiran_berkas"):
        with pytest.raises(PelanggaranCheck):
            await a.tulis_wajib(BarisAudit("t", "u", "s", p))
        with pytest.raises(PelanggaranCheck):
            await a.tulis(BarisAudit("t", "u", "s", p))
    await a.tulis_wajib(BarisAudit("t", "u", "s", "kartu_setuju", hasil="pra_tulis"))
    assert len(a.baris) == 1


@pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="tanpa DB: kontrak pg_constraint dilewati (urai migrasi tetap jalan)")
@pytest.mark.asyncio
async def test_kontrak_pg_constraint_bila_db_ada():
    import asyncpg
    try:
        c = await asyncpg.connect(os.environ["DATABASE_URL"], timeout=5)
    except Exception:  # noqa: BLE001
        pytest.skip("DB tak terjangkau")
    try:
        d = await c.fetchval("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'asisten_aksi_peristiwa_check'")
    finally:
        await c.close()
    if d is None:
        pytest.skip("tabel asisten_aksi belum ada di DB uji")
    assert frozenset(re.findall(r"'([a-z_]+)'::text", d)) == PERISTIWA_SAH
