"""B0c Kas & Bank: rekening baru boleh MENAUTKAN akun perkiraan kas/bank yang SUDAH ADA (pola Accurate: akun kas/bank lama dari impor/daftar
akun tak harus dibuat ulang). Flag per tenant `kasbank_tautkan_akun_v1` (tenant_features; MATI = perilaku lama persis).
`coa_id` sudah diterima POST /api/bank-accounts sejak awal (tipe ASSET/LIABILITY, 1:1 lewat uq_bank_accounts_tenant_coa); flag ini MENAMBAH pagar:
 (1) akun harus akun daftar (bukan induk/kelompok), AKTIF, dan akun kas/bank (is_cash atau kode 1-101/1-102/1-103; kartu kredit = tipe LIABILITY lama);
 (2) saldo awal > 0 + akun tertaut = TOLAK (saldo akun itu = jurnalnya; tak ada jurnal saldo awal baru, tak dibuang diam-diam: Law 8);
 (3) kalimat "sudah tertaut" menyebut rekening yang memegangnya;
 (4) kunci penasihat per (tenant, akun): dua tautan bersamaan ke akun yang sama = satu lolos, satunya 400 bersih (bukan galat unik DB);
 (5) jejak audit audit_logs `BANK_ACCOUNT_COA_LINKED` di transaksi yang sama (Law 12).
Tanpa jurnal baru, tanpa perubahan angka (Law 1/16); penentu dipakai BERSAMA oleh /preview dan POST (kasbank_rekening._rencana_coa)."""
import json
from decimal import Decimal

FLAG = "kasbank_tautkan_akun_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_COA = "SELECT is_header, is_active, is_cash, account_code FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2"
SQL_PEMEGANG = "SELECT account_name, is_active FROM bank_accounts WHERE tenant_id = $1 AND coa_id = $2 LIMIT 1"
PREFIKS_KAS_BANK = ("1-101", "1-102", "1-103")
KARTU = "credit_card"
PESAN_LAMA = "This CoA is already linked to another bank account"


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


def kunci_kunci(tid: str, coa_id) -> str:
    """Kunci penasihat tautan (Law 13); satu bentuk untuk router dan uji."""
    return f"BANK_TAUTKAN:{tid}:{str(coa_id).lower()}"


async def periksa(conn, tid: str, coa: dict, body, bl) -> None:
    """Dipanggil HANYA bila flag nyala dan akun sudah ada (tertaut, bukan rencana baru). Blok berkode; pratinjau mengumpulkan semuanya."""
    r = await conn.fetchrow(SQL_COA, coa["id"], tid)
    if r is None:
        return
    kode = f"{coa['account_code']} {coa['name']}"
    if r["is_header"]:
        bl.galat("COA_AKUN_INDUK", 400, f"Akun {kode} adalah akun induk (kelompok), bukan akun yang bisa dipakai rekening. Pilih akun di bawahnya.")
    elif not r["is_active"]:
        bl.galat("COA_TIDAK_AKTIF", 400, f"Akun {kode} sudah nonaktif. Aktifkan dulu di Daftar Akun, atau pilih akun lain.")
    if body.account_type != KARTU and not (r["is_cash"] is True or str(r["account_code"] or "").startswith(PREFIKS_KAS_BANK)):
        bl.galat("COA_BUKAN_KAS_BANK", 400, f"Akun {kode} bukan akun kas atau bank. Pilih akun kas/bank, atau kosongkan pilihan akun agar dibuatkan akun baru.")
    if Decimal(body.opening_balance or 0) > 0:
        bl.galat("TAUTAN_TANPA_SALDO_AWAL", 400, f"Akun {kode} sudah ada, jadi saldonya mengikuti jurnal akun itu dan tidak diberi saldo awal baru. "
                 "Kosongkan saldo awal, atau buat akun perkiraan baru.")


async def pesan_tertaut(conn, tid: str, coa_id) -> str:
    """Kalimat 400 COA_SUDAH_TERTAUT: bentuk lama bila flag mati; flag nyala menyebut rekening pemegangnya."""
    if not await aktif(conn, tid):
        return PESAN_LAMA
    p = await conn.fetchrow(SQL_PEMEGANG, tid, coa_id)
    if not p:
        return PESAN_LAMA
    return f"Akun ini sudah tertaut ke rekening '{p['account_name']}'" + (" (nonaktif)." if p["is_active"] is False else ".")


async def catat_tautan(conn, tid: str, user_id, bank_account_id, coa: dict, nama_rekening: str) -> None:
    """Satu baris audit_logs, atomik dengan INSERT rekening. Metadata = id/kode/nama akun saja (tak ada angka)."""
    await conn.execute(
        """INSERT INTO audit_logs (id, "eventType", entity_type, entity_id, tenant_id, source, metadata, success, "createdAt", "userId")
           VALUES (gen_random_uuid()::text, 'BANK_ACCOUNT_COA_LINKED', 'bank_account', $1::uuid, $2, 'api:bank-accounts', $3::jsonb, true, now(), $4)""",
        str(bank_account_id), tid,
        json.dumps({"coa_id": str(coa["id"]), "account_code": coa["account_code"], "coa_name": coa["name"], "account_name": nama_rekening}),
        str(user_id or "") or None)
