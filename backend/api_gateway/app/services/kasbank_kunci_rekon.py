"""C3 kunci rekonsiliasi (4 Des 2026; GO pemilik LANGSUNG di sesi BE2; pola Accurate/QBO "tanggal kunci rekonsiliasi").

Mutasi bertanggal <= tanggal rekening koran sesi rekonsiliasi SELESAI terakhir suatu rekening tak boleh ditambah: itu mengubah saldo yang
sudah dicocokkan dengan bank. Tanggal kunci DITURUNKAN = MAX(statement_date) sesi status 'completed' rekening itu (sesi selesai tak bisa
dibatalkan -- /cancel hanya untuk in_progress), jadi TANPA kolom/migrasi baru (rancangan awal: kolom bank_accounts.rekon_terkunci_s_d; diukur
tak perlu). Void mutasi yang sudah direkonsiliasi sudah diblok BANK_TX_RECONCILED (jaga_rekonsiliasi) -- tak diubah di sini.
Flag per tenant `kasbank_kunci_rekon_v1` (tenant_features); MATI = perilaku lama persis."""
from .bayar_keluar_rencana import Blok

FLAG = "kasbank_kunci_rekon_v1"
KODE = "REKON_TERKUNCI"

SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_KUNCI = """SELECT MAX(statement_date) FROM reconciliation_sessions
WHERE tenant_id = $1 AND account_id = $2 AND status = 'completed'"""


def pesan(tanggal, kunci, nama) -> str:
    return (f"Tanggal {tanggal} berada di periode yang sudah direkonsiliasi untuk rekening {nama} (sampai {kunci}). "
            "Gunakan tanggal sesudahnya, atau catat koreksi sebagai transaksi baru bertanggal setelah rekonsiliasi.")


async def tolak_bila_terkunci(conn, tid: str, rekening, tanggal, bl: Blok) -> None:
    """rekening = baris akun (kunci 'id' = bank_accounts.id, 'account_name'). Flag mati / tanggal kosong / belum pernah rekon = lolos."""
    if not rekening or tanggal is None:
        return
    if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        return
    kunci = await conn.fetchval(SQL_KUNCI, tid, rekening["id"])
    tgl = tanggal if hasattr(tanggal, "isoformat") else __import__("datetime").date.fromisoformat(str(tanggal)[:10])
    if kunci is not None and tgl <= kunci:
        bl.galat(KODE, 400, pesan(tgl.isoformat(), kunci.isoformat(), rekening.get("account_name") or "ini"))
