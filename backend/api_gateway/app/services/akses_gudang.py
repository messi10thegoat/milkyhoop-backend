"""PARITAS-4b (28 Nov 2026; DESAIN-akses-gudang-20261128; V516): akses gudang per pengguna, ikut Accurate (Pengguna -> Akses Gudang).
SATU penentu untuk pratinjau DAN tulis. Flag gelap `akses_gudang_v1` mati = semua gudang (perilaku lama).
Tanpa baris akses = SEMUA gudang. OWNER/ADMIN selalu semua."""
import contextvars
from typing import Iterable, Optional

from .galat_berkode import GalatBerkode

FLAG = "akses_gudang_v1"
PERAN_SEMUA = ("OWNER", "ADMIN")
KODE_TANPA_AKSES = "GUDANG_TANPA_AKSES"

# 4b-3: ctx pengguna AKTIF per permintaan (dipasang dependensi aplikasi `pasang_ctx`). Penentu bersama (stok_sesuai.gudang, pemindahan _rencana,
# grn_rencana, ...) memanggil `tolak()` TANPA mengubah tanda tangannya -> pratinjau DAN tulis lewat satu pemeriksaan. Tanpa ctx (tes/latar) = dilewati.
_CTX: contextvars.ContextVar = contextvars.ContextVar("akses_gudang_ctx", default=None)


async def pasang_ctx(request) -> None:
    u = getattr(request.state, "user", None)
    _CTX.set(ctx_dari(request) if u else None)


def pakai_ctx(ctx: Optional[dict]):
    """Untuk agen/latar (4b-5): jalankan penentu atas nama pengguna. -> token untuk _CTX.reset."""
    return _CTX.set(ctx)


def ada_ctx() -> bool:
    return _CTX.get() is not None


def kalimat(nama: str) -> str:
    return f"Anda tidak punya akses ke gudang {nama}. Minta pemilik menambahkannya di Pengguna → Akses Gudang."


async def tolak(conn, tid: str, warehouse_ids: Iterable, medan: str = "warehouse_id") -> Optional[dict]:
    """-> blok {code, status 403, message, field} untuk gudang PERTAMA di luar akses pengguna aktif, atau None. Baca saja."""
    ctx = _CTX.get()
    if not ctx or ctx.get("tenant_id") != tid:
        return None
    ids = [str(w) for w in warehouse_ids if w]
    if not ids:
        return None
    izin = await boleh(conn, ctx)
    if izin is None:
        return None
    luar = [w for w in dict.fromkeys(ids) if w not in izin]
    if not luar:
        return None
    rows = await conn.fetch("SELECT id::text AS id, name, is_system FROM warehouses WHERE tenant_id = $1 AND id::text = ANY($2::text[])", tid, luar)
    info = {r["id"]: r for r in rows}
    for w in luar:
        r = info.get(w)
        if r is not None and r["is_system"]:  # gudang sistem (Transit) bukan pilihan pengguna: tak dibatasi
            continue
        return {"code": KODE_TANPA_AKSES, "status": 403, "message": kalimat(r["name"] if r else "ini"), "field": medan}
    return None


async def izin_aktif(conn, tid: str) -> Optional[set]:
    """4b-4: himpunan gudang pengguna AKTIF (ctx permintaan) atau None = semua (tanpa ctx/flag mati/OWNER/tanpa baris)."""
    ctx = _CTX.get()
    if not ctx or ctx.get("tenant_id") != tid:
        return None
    return await boleh(conn, ctx)


def saring_baris(rows: list, izin: Optional[set], kolom: str = "id") -> list:
    """Murni: baris gudang yang boleh dipakai (izin None = semua)."""
    return list(rows) if izin is None else [r for r in rows if str(r[kolom]) in izin]


async def flag_nyala(conn, tid: str) -> bool:
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG)) is True


async def daftar(conn, tid: str, user_id) -> list:
    """Gudang yang dicentang untuk pengguna (kosong = semua). Tanpa flag/peran: data mentah untuk layar Pengguna."""
    rows = await conn.fetch(
        """SELECT a.warehouse_id, w.name FROM user_warehouse_access a JOIN warehouses w ON w.id = a.warehouse_id AND w.tenant_id = a.tenant_id
           WHERE a.tenant_id = $1 AND a.user_id = $2 ORDER BY w.name""", tid, user_id)
    return [{"warehouse_id": str(r["warehouse_id"]), "nama": r["name"]} for r in rows]


async def boleh(conn, ctx: dict) -> Optional[set]:
    """None = semua gudang; set(str uuid) = hanya itu. ctx: tenant_id, user_id, business_role_code (opsional)."""
    tid = ctx["tenant_id"]
    if (ctx.get("business_role_code") or "").upper() in PERAN_SEMUA or not ctx.get("user_id"):
        return None
    if not await flag_nyala(conn, tid):
        return None
    rows = await conn.fetch("SELECT warehouse_id FROM user_warehouse_access WHERE tenant_id = $1 AND user_id = $2", tid, ctx["user_id"])
    return {str(r["warehouse_id"]) for r in rows} or None


async def wajib(conn, ctx: dict, warehouse_ids: Iterable, medan: str = "warehouse_id") -> None:
    """Gudang di luar akses -> 403 GUDANG_TANPA_AKSES berkalimat (nama gudang). None/kosong dilewati."""
    ids = [str(w) for w in warehouse_ids if w]
    if not ids:
        return
    izin = await boleh(conn, ctx)
    if izin is None:
        return
    for w in ids:
        if w not in izin:
            nama = await conn.fetchval("SELECT name FROM warehouses WHERE id::text = $1 AND tenant_id = $2", w, ctx["tenant_id"]) or "ini"
            raise GalatBerkode(403, KODE_TANPA_AKSES, kalimat(nama), field=medan)


async def wajib_dok(conn, tid: str, warehouse_ids: Iterable) -> None:
    """Dokumen yang SUDAH ada: gudang (header/baris) di luar akses pengguna aktif -> 403 berkode (pola detail 403, DESAIN §5)."""
    b = await tolak(conn, tid, warehouse_ids)
    if b:
        raise GalatBerkode(b["status"], b["code"], b["message"], b["field"])


def saring(izin: Optional[set], kolom: str, nomor_param: int) -> str:
    """Potongan SQL ' AND <kolom>::text = ANY($n)' (izin None = '' ). Pemanggil menambahkan list(izin) sebagai parameter ke-n."""
    return "" if izin is None else f" AND {kolom}::text = ANY(${nomor_param}::text[])"


def teks_akses(gudang: list) -> str:
    return "Semua gudang" if not gudang else ", ".join(g["nama"] for g in gudang)


async def rencana_ganti(conn, tid: str, target_user_id: str, warehouse_ids: list) -> dict:
    """Pratinjau == tulis: validasi gudang milik usaha + aktif; dari_text/ke_text. Kosong = Semua gudang."""
    blocks, ids = [], []
    for w in warehouse_ids:
        s = str(w)
        if s not in ids:
            ids.append(s)
    gudang = []
    if ids:
        rows = await conn.fetch("SELECT id::text AS id, name, COALESCE(is_active, true) AS aktif FROM warehouses WHERE tenant_id = $1 AND id::text = ANY($2::text[])",
                                tid, ids)
        ada = {r["id"]: r for r in rows}
        for s in ids:
            r = ada.get(s)
            if r is None:
                blocks.append({"code": "GUDANG_TIDAK_DITEMUKAN", "status": 422, "message": "Gudang yang dipilih tidak ditemukan.", "field": "warehouse_ids"})
            elif not r["aktif"]:
                blocks.append({"code": "GUDANG_NONAKTIF", "status": 422, "message": f"Gudang {r['name']} nonaktif.", "field": "warehouse_ids"})
            else:
                gudang.append({"warehouse_id": s, "nama": r["name"]})
        gudang.sort(key=lambda g: g["nama"])
    lama = await daftar(conn, tid, target_user_id)
    return {"ok": not blocks, "blocks": blocks, "peringatan": [],
            "rencana": {"dari_text": teks_akses(lama), "ke_text": teks_akses(gudang), "gudang": gudang,
                        "berubah": sorted(g["warehouse_id"] for g in lama) != sorted(g["warehouse_id"] for g in gudang)}}


async def ganti(conn, tid: str, target_user_id: str, gudang: list, actor_id) -> None:
    """Tulis ganti-semua (DI DALAM transaksi pemanggil)."""
    await conn.execute("DELETE FROM user_warehouse_access WHERE tenant_id = $1 AND user_id = $2", tid, target_user_id)
    for g in gudang:
        await conn.execute("INSERT INTO user_warehouse_access (tenant_id, user_id, warehouse_id, created_by) VALUES ($1, $2, $3::uuid, $4)",
                           tid, target_user_id, g["warehouse_id"], actor_id)


def ctx_dari(request) -> dict:
    """ctx penentu dari request.state.user (business_role_code diisi permission_middleware)."""
    u = getattr(request.state, "user", None) or {}
    return {"tenant_id": u.get("tenant_id"), "user_id": u.get("user_id"), "business_role_code": u.get("business_role_code")}
