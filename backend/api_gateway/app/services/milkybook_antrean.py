"""MilkyBook MB-U7 — antrean dokumen latar (V535 milkybook_antrean; flag gelap milkybook_antrean_v1).

Satu dokumen = satu pekerjaan = satu SESI ANAK (putaran.giliran apa adanya; tak bentrok dgn obrolan aktif).
Auth (putusan MASTER 7 Des, A+C, tanpa kredensial baru):
- A: pekerjaan dijalankan di latar memakai token permintaan unggah, HANYA di memori proses (tak pernah disimpan).
- C: yatim (restart / sewa habis / token kedaluwarsa) -> 'menunggu' (bukan gagal); dilanjutkan saat pengguna yang SAMA
  aktif lagi (poll ringan) dgn token barunya. Sewa (sewa_sampai) + kunci idempoten per berkas.
Nol tulis uang/jurnal: draf hanya lewat Setuju kartu (rute lama).
"""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Optional

FLAG = "milkybook_antrean_v1"
SEWA_DETIK = 180            # > batas giliran berkas langganan; diperpanjang selagi berjalan
MAKS_PERCOBAAN = 2
STATUS = ("antre", "proses", "menunggu", "siap", "gagal", "ditinjau")
KOLOM = "id, sesi_id, berkas, status, percobaan, galat, kartu_id, dibuat, selesai_at"


def kunci_idempoten(user_id: str, isi: bytes) -> str:
    """Unggah ulang berkas yang SAMA oleh pengguna yang sama = pekerjaan yang sama (UNIQUE tenant, kunci)."""
    return hashlib.sha256(user_id.encode() + b"\0" + isi).hexdigest()


def _sekarang() -> datetime:
    return datetime.now(timezone.utc)


async def _tenant(conn, tid: str):
    await conn.execute("SELECT set_config('app.tenant_id', $1, true)", tid)


def _baris(r) -> dict:
    d = dict(r)
    d["id"] = str(d["id"])
    if isinstance(d.get("berkas"), str):
        d["berkas"] = json.loads(d["berkas"])
    return d


async def tambah(conn, tenant_id: str, user_id: str, sesi_id: str, berkas: dict, kunci: str) -> tuple[dict, bool]:
    """(pekerjaan, baru). Kunci sama = baris lama dikembalikan apa adanya (tanpa pekerjaan ganda)."""
    await _tenant(conn, tenant_id)
    r = await conn.fetchrow(
        f"INSERT INTO milkybook_antrean (tenant_id, user_id, sesi_id, berkas, kunci_idempoten) VALUES ($1,$2,$3,$4::jsonb,$5) "
        f"ON CONFLICT (tenant_id, kunci_idempoten) DO NOTHING RETURNING {KOLOM}",
        tenant_id, user_id, sesi_id, json.dumps(berkas), kunci)
    if r is not None:
        return _baris(r), True
    lama = await conn.fetchrow(f"SELECT {KOLOM} FROM milkybook_antrean WHERE tenant_id=$1 AND kunci_idempoten=$2", tenant_id, kunci)
    return _baris(lama), False


async def klaim(conn, tenant_id: str, user_id: str, job_id: Optional[str] = None) -> Optional[dict]:
    """Ambil SATU pekerjaan 'antre'/'menunggu' milik pengguna (token yang dipegang pemanggil = milik pengguna itu).
    FOR UPDATE SKIP LOCKED = aman lintas replika; batas paralel per tenant = 1 (ada 'proses' bersewa sah -> None)."""
    await _tenant(conn, tenant_id)
    async with conn.transaction():
        if await conn.fetchval("SELECT 1 FROM milkybook_antrean WHERE tenant_id=$1 AND status='proses' AND sewa_sampai > now() LIMIT 1",
                               tenant_id):
            return None
        r = await conn.fetchrow(
            "SELECT id FROM milkybook_antrean WHERE tenant_id=$1 AND user_id=$2 AND status IN ('antre','menunggu') "
            "AND ($3::uuid IS NULL OR id=$3::uuid) ORDER BY dibuat LIMIT 1 FOR UPDATE SKIP LOCKED",
            tenant_id, user_id, job_id)
        if r is None:
            return None
        b = await conn.fetchrow(
            f"UPDATE milkybook_antrean SET status='proses', percobaan=percobaan+1, mulai_at=now(), "
            f"sewa_sampai=now() + make_interval(secs => $2) WHERE id=$1 RETURNING {KOLOM}", r["id"], SEWA_DETIK)
        return _baris(b)


async def perpanjang(conn, tenant_id: str, job_id: str) -> None:
    await _tenant(conn, tenant_id)
    await conn.execute("UPDATE milkybook_antrean SET sewa_sampai=now() + make_interval(secs => $2) WHERE id=$1 AND status='proses'",
                       job_id, SEWA_DETIK)


async def selesai(conn, tenant_id: str, job_id: str, *, kartu_id: Optional[str] = None, galat: Optional[str] = None,
                  perlu_jawaban: bool = False) -> None:
    """kartu_id -> 'siap'; perlu_jawaban (agen bertanya, tanpa kartu) -> 'siap' kartu_id NULL; galat -> 'gagal'.
    Hanya dari 'proses' (idempoten)."""
    await _tenant(conn, tenant_id)
    status = "siap" if (kartu_id or perlu_jawaban) else "gagal"
    await conn.execute("UPDATE milkybook_antrean SET status=$2, kartu_id=$3, galat=$4, selesai_at=now(), sewa_sampai=NULL "
                       "WHERE id=$1 AND status='proses'", job_id, status, kartu_id, (galat or None) and galat[:500])


async def tertunda(conn, tenant_id: str, job_id: str, alasan: str = "token") -> None:
    """Token kedaluwarsa di tengah jalan -> 'menunggu' (bukan gagal); percobaan dikembalikan (bukan salah dokumen)."""
    await _tenant(conn, tenant_id)
    await conn.execute("UPDATE milkybook_antrean SET status='menunggu', percobaan=GREATEST(percobaan-1,0), sewa_sampai=NULL "
                       "WHERE id=$1 AND status='proses'", job_id)


async def pulihkan_yatim(conn, tenant_id: str) -> int:
    """'proses' bersewa habis (restart/window) -> 'menunggu'; yang sudah MAKS_PERCOBAAN kali -> 'gagal' (jujur, tanpa ulang tanpa akhir)."""
    await _tenant(conn, tenant_id)
    gagal = await conn.execute(
        "UPDATE milkybook_antrean SET status='gagal', galat='Dokumen ini dua kali terhenti di tengah jalan. Unggah ulang untuk mencoba lagi.', "
        "selesai_at=now(), sewa_sampai=NULL WHERE tenant_id=$1 AND status='proses' AND sewa_sampai <= now() AND percobaan >= $2",
        tenant_id, MAKS_PERCOBAAN)
    tunggu = await conn.execute(
        "UPDATE milkybook_antrean SET status='menunggu', sewa_sampai=NULL WHERE tenant_id=$1 AND status='proses' AND sewa_sampai <= now()",
        tenant_id)
    return int(gagal.split()[-1]) + int(tunggu.split()[-1])


async def ditinjau(conn, tenant_id: str, kartu_id: str) -> None:
    """Kartu di-Setuju/Tolak lewat rute kartu lama -> pekerjaan keluar dari 'Tinjau (N)'."""
    await _tenant(conn, tenant_id)
    await conn.execute("UPDATE milkybook_antrean SET status='ditinjau' WHERE tenant_id=$1 AND kartu_id=$2 AND status='siap'",
                       tenant_id, kartu_id)


async def daftar(conn, tenant_id: str, user_id: str, batas: int = 50) -> list:
    """Milik pengguna, belum ditinjau, terbaru dulu. Sumber lencana 'Tinjau (N)' = status 'siap'."""
    await _tenant(conn, tenant_id)
    rs = await conn.fetch(f"SELECT {KOLOM} FROM milkybook_antrean WHERE tenant_id=$1 AND user_id=$2 AND status <> 'ditinjau' "
                          f"ORDER BY dibuat DESC LIMIT $3", tenant_id, user_id, batas)
    return [_baris(r) for r in rs]


TEKS_STATUS = {
    "antre": "Menunggu giliran",
    "proses": "Sedang dibaca",
    "menunggu": "Menunggu Anda kembali online",
    "siap": "Siap ditinjau",
    "gagal": "Gagal dibaca",
}


TEKS_PERLU_JAWABAN = "Perlu jawaban Anda"


def tampil(job: dict) -> dict:
    """Bentuk untuk FE: teks status dari server (FE tak merangkai)."""
    b = job.get("berkas") or {}
    teks = TEKS_PERLU_JAWABAN if job["status"] in ("siap", "ditinjau") and not job.get("kartu_id") else TEKS_STATUS.get(job["status"], job["status"])
    return {"id": job["id"], "nama": b.get("nama"), "status": job["status"], "status_teks": teks,
            "sesi_id": job["sesi_id"], "kartu_id": job.get("kartu_id"), "galat": job.get("galat")}
