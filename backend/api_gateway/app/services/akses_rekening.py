"""B5 Kas & Bank (2 Des 2026; V521; GO pemilik LANGSUNG di BE3): akses REKENING per pengguna, ikut Accurate (Pengguna -> Akses Kas/Bank).
Pola SAMA dengan akses_gudang (V516). SATU penentu untuk pratinjau DAN tulis. Flag gelap `akses_rekening_v1` mati = semua rekening (perilaku lama).
Tanpa baris akses = SEMUA rekening. OWNER/ADMIN selalu semua. Laporan (Neraca/Arus Kas/Buku Besar) TIDAK disaring.
ctx pengguna aktif = contextvar akses_gudang (dipasang dependensi aplikasi main._ag_ctx untuk SETIAP permintaan) -> tanpa dependensi baru."""
from typing import Iterable, Optional

from . import akses_gudang as AG
from .galat_berkode import GalatBerkode

FLAG = "akses_rekening_v1"
PERAN_SEMUA = AG.PERAN_SEMUA
KODE_TANPA_AKSES = "REKENING_TANPA_AKSES"


def kalimat(nama: str) -> str:
    return f"Anda tidak punya akses ke rekening {nama}. Minta pemilik menambahkannya di Pengguna → Akses Rekening."


async def flag_nyala(conn, tid: str) -> bool:
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG)) is True


async def boleh(conn, ctx: Optional[dict]) -> Optional[set]:
    """None = semua rekening; set(str uuid) = hanya itu. ctx: tenant_id, user_id, business_role_code."""
    if not ctx or not ctx.get("user_id"):
        return None
    if (ctx.get("business_role_code") or "").upper() in PERAN_SEMUA:
        return None
    tid = ctx["tenant_id"]
    if not await flag_nyala(conn, tid):
        return None
    rows = await conn.fetch("SELECT bank_account_id FROM user_bank_account_access WHERE tenant_id = $1 AND user_id = $2", tid, ctx["user_id"])
    return {str(r["bank_account_id"]) for r in rows} or None


async def izin_aktif(conn, tid: str) -> Optional[set]:
    """Himpunan rekening pengguna AKTIF (ctx permintaan) atau None = semua (tanpa ctx/flag mati/OWNER/ADMIN/tanpa baris)."""
    ctx = AG._CTX.get()
    if not ctx or ctx.get("tenant_id") != tid:
        return None
    return await boleh(conn, ctx)


def saring_baris(rows: list, izin: Optional[set], kolom: str = "id") -> list:
    """Murni: baris rekening yang boleh (izin None = semua)."""
    return list(rows) if izin is None else [r for r in rows if str(r[kolom]) in izin]


def saring(izin: Optional[set], kolom: str, nomor_param: int) -> str:
    """Potongan SQL ' AND <kolom>::text = ANY($n::text[])' (izin None = ''). Pemanggil menambahkan list(izin) sebagai parameter ke-n."""
    return "" if izin is None else f" AND {kolom}::text = ANY(${nomor_param}::text[])"


async def tolak(conn, tid: str, bank_account_ids: Iterable, medan: str = "bank_account_id") -> Optional[dict]:
    """-> blok {code, status 403, message, field} untuk rekening PERTAMA di luar akses pengguna aktif, atau None. Baca saja.
    Transfer: kirim KEDUA rekening (putusan pemilik: wajib akses dua-duanya)."""
    ids = [str(b) for b in bank_account_ids if b]
    if not ids:
        return None
    izin = await izin_aktif(conn, tid)
    if izin is None:
        return None
    # nilai bisa id rekening ATAU coa_id rekening (Terima Pembayaran/Bayar Tagihan mengirim akun CoA kas/bank) -> petakan ke id rekening
    rows = await conn.fetch("SELECT id::text AS id, coa_id::text AS coa, account_name FROM bank_accounts WHERE tenant_id = $1 "
                            "AND (id::text = ANY($2::text[]) OR coa_id::text = ANY($2::text[]))", tid, ids)
    peta = {}
    for r in rows:
        peta[r["id"]] = r
        if r["coa"]:
            peta[r["coa"]] = r
    for b in dict.fromkeys(ids):
        r = peta.get(b)
        if r is None:      # bukan rekening kas/bank (mis. akun CoA lain) -> bukan urusan penentu ini
            continue
        if r["id"] not in izin:
            return {"code": KODE_TANPA_AKSES, "status": 403, "message": kalimat(r["account_name"] or "ini"), "field": medan}
    return None


async def wajib(conn, tid: str, bank_account_ids: Iterable, medan: str = "bank_account_id") -> None:
    """Rekening di luar akses pengguna aktif -> 403 REKENING_TANPA_AKSES berkalimat. None/kosong dilewati."""
    b = await tolak(conn, tid, bank_account_ids, medan)
    if b:
        raise GalatBerkode(b["status"], b["code"], b["message"], field=b["field"])


async def daftar(conn, tid: str, user_id) -> list:
    """Rekening yang dicentang untuk pengguna (kosong = semua). Data mentah untuk layar Pengguna."""
    rows = await conn.fetch(
        """SELECT a.bank_account_id, b.account_name FROM user_bank_account_access a
           JOIN bank_accounts b ON b.id = a.bank_account_id AND b.tenant_id = a.tenant_id
           WHERE a.tenant_id = $1 AND a.user_id = $2 ORDER BY b.account_name""", tid, user_id)
    return [{"bank_account_id": str(r["bank_account_id"]), "nama": r["account_name"]} for r in rows]


def teks_akses(rekening: list) -> str:
    return "Semua rekening" if not rekening else ", ".join(r["nama"] for r in rekening)


async def rencana_ganti(conn, tid: str, target_user_id: str, bank_account_ids: list) -> dict:
    """Pratinjau == tulis: validasi rekening milik usaha + aktif; dari_text/ke_text. Kosong = Semua rekening."""
    blocks, ids = [], []
    for b in bank_account_ids:
        s = str(b)
        if s not in ids:
            ids.append(s)
    rekening = []
    if ids:
        rows = await conn.fetch("SELECT id::text AS id, account_name, COALESCE(is_active, true) AS aktif FROM bank_accounts "
                                "WHERE tenant_id = $1 AND id::text = ANY($2::text[])", tid, ids)
        ada = {r["id"]: r for r in rows}
        for s in ids:
            r = ada.get(s)
            if r is None:
                blocks.append({"code": "REKENING_TIDAK_DITEMUKAN", "status": 422, "message": "Rekening yang dipilih tidak ditemukan.", "field": "bank_account_ids"})
            elif not r["aktif"]:
                blocks.append({"code": "REKENING_NONAKTIF", "status": 422, "message": f"Rekening {r['account_name']} nonaktif.", "field": "bank_account_ids"})
            else:
                rekening.append({"bank_account_id": s, "nama": r["account_name"]})
        rekening.sort(key=lambda g: g["nama"])
    lama = await daftar(conn, tid, target_user_id)
    return {"ok": not blocks, "blocks": blocks, "peringatan": [],
            "rencana": {"dari_text": teks_akses(lama), "ke_text": teks_akses(rekening), "rekening": rekening,
                        "berubah": sorted(g["bank_account_id"] for g in lama) != sorted(g["bank_account_id"] for g in rekening)}}


async def ganti(conn, tid: str, target_user_id: str, rekening: list, actor_id) -> None:
    """Tulis ganti-semua (DI DALAM transaksi pemanggil)."""
    await conn.execute("DELETE FROM user_bank_account_access WHERE tenant_id = $1 AND user_id = $2", tid, target_user_id)
    for r in rekening:
        await conn.execute("INSERT INTO user_bank_account_access (tenant_id, user_id, bank_account_id, created_by) VALUES ($1, $2, $3::uuid, $4)",
                           tid, target_user_id, r["bank_account_id"], actor_id)


MEDAN_REKENING = ("bank_account_id", "from_bank_id", "to_bank_id", "from_bank_account_id", "to_bank_account_id")
_TANPA_PERIKSA = ("/api/team-members/",)   # kelola akses (OWNER) memuat id rekening sebagai DATA, bukan transaksi


def kumpulkan_id(path_params: dict, badan) -> list:
    """Murni: id rekening dari parameter jalur + medan rekening di badan JSON (tingkat atas DAN tiap dict di daftar tingkat atas)."""
    ids = [path_params.get("bank_account_id")]
    def _dari(d):
        for k in MEDAN_REKENING:
            v = d.get(k)
            if isinstance(v, str):
                ids.append(v)
    if isinstance(badan, dict):
        _dari(badan)
        for v in badan.values():
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, dict):
                        _dari(x)
    return [i for i in ids if i]


async def periksa_permintaan(request) -> None:
    """Dependensi aplikasi (main._ag_ctx): SATU titik penegakan untuk SEMUA rute (pratinjau DAN tulis, GET ber-jalur rekening).
    Lewat cepat tanpa DB bila tanpa ctx / OWNER-ADMIN / tak ada id rekening. Flag mati = tanpa efek."""
    from starlette.requests import Request
    if not isinstance(request, Request) or not request.url.path.startswith("/api/") or request.url.path.startswith(_TANPA_PERIKSA):
        return
    ctx = AG._CTX.get()
    if not ctx or not ctx.get("user_id") or (ctx.get("business_role_code") or "").upper() in PERAN_SEMUA:
        return
    badan = None
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and "json" in (request.headers.get("content-type") or ""):
        try:
            badan = await request.json()   # Starlette menyimpan badan -> handler tetap bisa membaca
        except Exception:
            badan = None
    ids = kumpulkan_id(dict(request.path_params or {}), badan)
    if not ids:
        return
    from .db_pool import get_db_pool
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        await wajib(conn, ctx["tenant_id"], ids)
