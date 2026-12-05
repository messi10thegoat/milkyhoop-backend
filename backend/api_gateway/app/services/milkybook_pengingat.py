"""MilkyBook v5 tahap 3 — pengingat jatuh tempo faktur pembelian (KONTRAK-MILKYBOOK-DRAF-v5 §9; V529; flag gelap milkybook_pengingat_v1).

Kanal = di dalam aplikasi. Penjadwal = poller lifespan:
- HANYA tenant ber-flag (kueri flag dulu; tenant tanpa flag tak pernah disentuh — uji k1 kontrol merah).
- KUNCI TUNGGAL lintas worker/replika: pg_try_advisory_lock(KUNCI_POLLER) per putaran; tak dapat = lewati putaran (syarat MASTER 5 Des).
- Idempoten: transisi `UPDATE ... WHERE status='menunggu'` (baris sama tak diproses dua kali); tawaran = UNIQUE(tenant, bill, kapan).
- Tak menahan startup/healthz: dijalankan create_task, tiap putaran dibungkus timeout + except (syarat MASTER).
- Nol tulis uang/jurnal. Sisa tagihan = tagihan_daftar.sisa_tagihan (jurnal; draf = amount) — satu sumber.
"""
import asyncio
import logging
from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from .tagihan_daftar import rincian_satu, sisa_tagihan, _void
from .teks_giro_anggaran import uang_text

logger = logging.getLogger(__name__)

FLAG = "milkybook_pengingat_v1"
WIB = timezone(timedelta(hours=7))
JAM = time(9, 0)
KUNCI_POLLER = 529_0001          # advisory lock tunggal penjadwal (V529)
INTERVAL_DETIK = 300
BATAS_DETIK = 60                 # satu putaran tak boleh lebih lama dari ini
BULAN = ("Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des")


def tgl_text(d: date) -> str:
    return f"{d.day} {BULAN[d.month - 1]} {d.year}"


def rencana(due: Optional[date], hari_ini: date) -> Optional[dict]:
    """Waktu & teks tawaran (server). None = tanpa jatuh tempo → tanpa tawaran."""
    if due is None:
        return None
    besok = hari_ini + timedelta(days=1)
    if due <= hari_ini:
        hari, pid = besok, "rem_besok"
        teks = "Jatuh tempo hari ini. Mau diingatkan?" if due == hari_ini else f"Sudah lewat jatuh tempo ({tgl_text(due)}). Mau diingatkan?"
        label = "Ingatkan besok 09.00 bila belum lunas"
    else:
        hari = max(due - timedelta(days=1), besok)
        pid = "rem_h1"
        teks = f"Jatuh tempo {tgl_text(due)}. Mau diingatkan?"
        label = f"Ingatkan {tgl_text(hari)} 09.00 bila belum lunas"
    kapan = datetime.combine(hari, JAM, tzinfo=WIB)
    return {"teks": teks, "pilihan": [{"id": pid, "label": label}], "kapan": kapan}


def hari_ini_wib(now: Optional[datetime] = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(WIB).date()


async def _tenant(conn, tid: str):
    await conn.execute("SELECT set_config('app.tenant_id', $1, true)", tid)


async def tawaran(conn, tenant_id: str, bill_id, fitur: list) -> Optional[dict]:
    """Peristiwa `tawaran_pengingat` sesudah Setuju v5. None bila flag mati / tanpa due_date."""
    if FLAG not in (fitur or []):
        return None
    b = await conn.fetchrow("SELECT due_date FROM bills WHERE id = $1 AND tenant_id = $2", bill_id, tenant_id)
    r = rencana(b["due_date"] if b else None, hari_ini_wib())
    if r is None:
        return None
    return {"jenis": "tawaran_pengingat", "bill_id": str(bill_id), "teks": r["teks"], "pilihan": r["pilihan"]}


async def pasang(conn, tenant_id: str, user_id, bill_id, pilihan_id: str) -> tuple:
    """POST /pengingat. (status_http, isi). Ulang = baris sama (UNIQUE)."""
    b = await conn.fetchrow("SELECT due_date FROM bills WHERE id = $1 AND tenant_id = $2", bill_id, tenant_id)
    if b is None:
        return 404, {"detail": "Faktur tidak ditemukan."}
    r = rencana(b["due_date"], hari_ini_wib())
    if r is None or pilihan_id not in {p["id"] for p in r["pilihan"]}:
        return 422, {"detail": [{"path": "pilihan_id", "pesan": "Pilihan pengingat tidak berlaku untuk faktur ini."}]}
    async with conn.transaction():
        await _tenant(conn, tenant_id)
        row = await conn.fetchrow(
            "INSERT INTO milkybook_pengingat (tenant_id, bill_id, kapan, dibuat_oleh) VALUES ($1,$2,$3,$4) "
            "ON CONFLICT (tenant_id, bill_id, kapan) DO NOTHING RETURNING id, kapan", tenant_id, bill_id, r["kapan"], user_id)
        baru = row is not None
        if not baru:
            row = await conn.fetchrow("SELECT id, kapan FROM milkybook_pengingat WHERE tenant_id=$1 AND bill_id=$2 AND kapan=$3",
                                      tenant_id, bill_id, r["kapan"])
    k = row["kapan"].astimezone(WIB)
    return (201 if baru else 200), {"id": str(row["id"]), "kapan": k.isoformat(),
                                    "kapan_text": f"{tgl_text(k.date())} {k:%H.%M}",
                                    "teks": f"Diingatkan {tgl_text(k.date())} {k:%H.%M} bila belum lunas."}


async def daftar_tampil(conn, tenant_id: str) -> list:
    async with conn.transaction():
        await _tenant(conn, tenant_id)
        rows = await conn.fetch(
            "SELECT p.id, p.bill_id, b.invoice_number, b.vendor_name, b.due_date, b.status, b.status_v2, b.amount "
            "FROM milkybook_pengingat p JOIN bills b ON b.id = p.bill_id AND b.tenant_id = p.tenant_id "
            "WHERE p.tenant_id = $1 AND p.status = 'tampil' AND p.dibaca_at IS NULL ORDER BY p.kapan", tenant_id)
        out = []
        for r in rows:
            sisa = sisa_tagihan(r["status"], r["status_v2"], await rincian_satu(conn, tenant_id, r["bill_id"]), r["amount"])
            jt = tgl_text(r["due_date"]) if r["due_date"] else None
            out.append({"id": str(r["id"]), "bill_id": str(r["bill_id"]), "nomor": r["invoice_number"], "vendor": r["vendor_name"],
                        "sisa_text": uang_text(sisa), "jatuh_tempo_text": jt,
                        "teks": f"{r["invoice_number"] or 'Faktur'} {r['vendor_name'] or ''} belum lunas — sisa {uang_text(sisa)}, jatuh tempo {jt}."})
    return out


async def baca(conn, tenant_id: str, pid) -> bool:
    async with conn.transaction():
        await _tenant(conn, tenant_id)
        r = await conn.execute("UPDATE milkybook_pengingat SET dibaca_at = now() WHERE id = $1 AND tenant_id = $2 AND dibaca_at IS NULL",
                               pid, tenant_id)
    return r != "UPDATE 0"


async def proses_tenant(conn, tenant_id: str, now: datetime) -> dict:
    hasil = {"tampil": 0, "lunas": 0, "batal": 0}
    async with conn.transaction():
        await _tenant(conn, tenant_id)
        rows = await conn.fetch(
            "SELECT p.id, p.bill_id, b.status, b.status_v2, b.amount FROM milkybook_pengingat p "
            "JOIN bills b ON b.id = p.bill_id AND b.tenant_id = p.tenant_id "
            "WHERE p.tenant_id = $1 AND p.status = 'menunggu' AND p.kapan <= $2 ORDER BY p.kapan LIMIT 500", tenant_id, now)
        for r in rows:
            if _void(r["status"], r["status_v2"]):
                st = "batal"
            else:
                sisa = sisa_tagihan(r["status"], r["status_v2"], await rincian_satu(conn, tenant_id, r["bill_id"]), r["amount"])
                st = "lunas" if sisa <= 0 else "tampil"
            res = await conn.execute(
                "UPDATE milkybook_pengingat SET status = $1, tampil_at = CASE WHEN $1 = 'tampil' THEN now() END "
                "WHERE id = $2 AND status = 'menunggu'", st, r["id"])
            if res != "UPDATE 0":
                hasil[st] += 1
        if hasil["tampil"]:
            await conn.execute("SELECT pg_notify('milkybook_pengingat', $1)", tenant_id)
    return hasil


async def putaran(pool, now: Optional[datetime] = None) -> Optional[dict]:
    """Satu putaran. None = kunci dipegang poller lain (dilewati)."""
    now = now or datetime.now(timezone.utc)
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT pg_try_advisory_lock($1)", KUNCI_POLLER):
            return None
        try:
            tenants = [r["tenant_id"] for r in await conn.fetch(
                "SELECT tenant_id FROM tenant_features WHERE feature = $1 AND enabled", FLAG)]
            total = {}
            for tid in tenants:
                total[tid] = await proses_tenant(conn, tid, now)
            return total
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", KUNCI_POLLER)


async def poller(pool, interval: int = INTERVAL_DETIK):
    await asyncio.sleep(30)  # beri napas startup; healthz tak menunggu
    while True:
        try:
            await asyncio.wait_for(putaran(pool), timeout=BATAS_DETIK)
        except Exception as e:  # noqa: BLE001  — DB lambat/gagal: catat, putaran berikut mencoba lagi
            logger.warning("[PENGINGAT] putaran gagal: %s", type(e).__name__)
        await asyncio.sleep(interval)
