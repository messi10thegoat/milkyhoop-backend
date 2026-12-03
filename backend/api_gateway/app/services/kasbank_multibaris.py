"""C1 Kas&Bank: Uang Masuk/Keluar MULTI-BARIS akun + pajak per baris (pola Accurate "Penerimaan/Pembayaran Lain"). Flag gelap kasbank_multibaris_v1 + tabel V520.
ADITIF: body tanpa `baris` memakai jalur tunggal lama persis (contra_account_id + amount). Penentu SATU untuk pratinjau dan tulis (kasbank_tulis.rencana_tx_manual cabang `baris`).
Jurnal Uang Masuk: Dr rekening (Σ baris + Σ pajak); Cr tiap akun baris; Cr akun pajak per kode (PPN keluaran). Uang Keluar: kebalikannya (PPN masukan). Seimbang karena dibangun dari
angka yang sama (Law 4). Pajak: tax_codes tenant, aktif, arah = output (masuk) / input (keluar), EKSKLUSIF, bukan pemotongan (PPh/withholding = belum didukung -> blok), akun = tax_codes.coa_id;
nilai = ROUND_HALF_UP(jumlah x faktor DPP x tarif/100) ke rupiah (pembulatan rupiah). Jumlah baris bulat rupiah (> 0)."""
import uuid as uuid_module
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from . import teks_galat as tg
from .bayar_keluar_rencana import periode_terbuka

FLAG = "kasbank_multibaris_v1"
ARAH_PAJAK = {"in": "output", "out": "input"}


async def aktif(conn, tid: str) -> bool:
    """Flag nyala DAN tabel V520 ada (flag tanpa migrasi tak boleh menulis)."""
    if (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG)) is not True:
        return False
    return (await conn.fetchval("SELECT to_regclass('public.bank_transaction_lines') IS NOT NULL")) is True


def hitung_pajak(jumlah: int, tc: dict) -> int:
    """PPN eksklusif: jumlah x (dpp_num/dpp_den) x tarif/100, ROUND_HALF_UP ke rupiah."""
    num, den = int(tc.get("dpp_factor_num") or 1), int(tc.get("dpp_factor_den") or 1) or 1
    return int((Decimal(jumlah) * num / den * Decimal(str(tc["rate"] or 0)) / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def alasan_pajak_tolak(tc, arah: str):
    """None = sah. Selain itu (kode, pesan)."""
    if not tc:
        return "PAJAK_TIDAK_DITEMUKAN", "Kode pajak tidak ditemukan."
    if not tc["is_active"]:
        return "PAJAK_TIDAK_AKTIF", "Kode pajak tidak aktif."
    if tc.get("is_withholding"):
        return "PAJAK_BELUM_DIDUKUNG", "Pajak pemotongan (PPh) belum didukung pada Uang Masuk/Keluar multi-baris."
    if tc.get("is_inclusive"):
        return "PAJAK_BELUM_DIDUKUNG", "Pajak termasuk-harga belum didukung pada Uang Masuk/Keluar multi-baris; pakai pajak eksklusif."
    if Decimal(str(tc["rate"] or 0)) == 0:
        return None
    if tc.get("direction") != ARAH_PAJAK[arah]:
        return "PAJAK_ARAH_SALAH", ("Uang masuk memakai pajak penjualan (keluaran)." if arah == "in" else "Uang keluar memakai pajak pembelian (masukan).")
    if not tc.get("coa_id"):
        return "PAJAK_TANPA_AKUN", "Kode pajak belum punya akun pajak."
    return None


def susun(arah: str, bank_coa, baris: list, memo_umum: str) -> dict:
    """MURNI. baris = [{account_id, amount, memo, tax_code_id, tax_amount, tax_coa_id, tax_kode}] (tax_* sudah dihitung). -> {jurnal, jumlah, pajak_total, baris_rinci}.
    jurnal = [(account_id, debit, kredit, memo)] seimbang; urutan: sisi bank dulu, lalu baris, lalu pajak (gabung per akun pajak)."""
    masuk = arah == "in"
    sub = sum(b["amount"] for b in baris)
    pajak_total = sum(b["tax_amount"] for b in baris)
    total = sub + pajak_total
    lawan = []
    for b in baris:
        d, k = (Decimal(0), Decimal(b["amount"])) if masuk else (Decimal(b["amount"]), Decimal(0))
        lawan.append((b["account_id"], d, k, b["memo"] or memo_umum))
    per_akun = {}
    for b in baris:
        if b["tax_amount"]:
            per_akun.setdefault((b["tax_coa_id"], b["tax_kode"]), 0)
            per_akun[(b["tax_coa_id"], b["tax_kode"])] += b["tax_amount"]
    for (coa, kode), n in per_akun.items():
        d, k = (Decimal(0), Decimal(n)) if masuk else (Decimal(n), Decimal(0))
        lawan.append((coa, d, k, f"{kode} - {memo_umum}"))
    sisi_bank = (bank_coa, Decimal(total), Decimal(0), memo_umum) if masuk else (bank_coa, Decimal(0), Decimal(total), memo_umum)
    return {"jurnal": [sisi_bank, *lawan] if masuk else [*lawan, sisi_bank], "jumlah": total, "pajak_total": pajak_total,
            "baris_rinci": [{"account_id": b["account_id"], "amount": b["amount"], "memo": b["memo"], "tax_code_id": b["tax_code_id"], "tax_amount": b["tax_amount"]} for b in baris]}


async def rencana(conn, tid: str, ba_id, body, pratinjau: bool, bl, hasil: dict, a) -> dict:
    """Cabang `baris` dari KT.rencana_tx_manual (rekening sudah dibaca + hasil/bl disiapkan). Urutan blok: flag, arah, tiap baris (akun lawan = penentu jalur tunggal), pajak, periode, KAS_MINUS."""
    from . import kasbank_tulis as KT

    if not await aktif(conn, tid):
        bl.galat("MULTIBARIS_BELUM_AKTIF", 404, "Uang masuk/keluar banyak baris belum diaktifkan untuk usaha ini.")
        return hasil
    arah = body.direction
    baris, ids_pajak = [], {str(b.tax_code_id) for b in body.baris if b.tax_code_id}
    pajak = {}
    if ids_pajak:
        try:
            rows = await conn.fetch("SELECT id, code, rate, direction, is_inclusive, is_withholding, is_active, coa_id, dpp_factor_num, dpp_factor_den FROM tax_codes "
                                    "WHERE tenant_id = $1 AND id = ANY($2::uuid[])", tid, [UUID(x) for x in ids_pajak])
            pajak = {str(r["id"]): dict(r) for r in rows}
        except (ValueError, TypeError):
            bl.galat("PAJAK_TIDAK_SAH", 400, "Kode pajak tidak valid.")
    for n, b in enumerate(body.baris, 1):
        lawan = await KT.cek_akun_lawan(conn, tid, bl, a, b.account_id)
        tc = pajak.get(str(b.tax_code_id)) if b.tax_code_id else None
        t_amt, t_coa, t_kode = 0, None, None
        if b.tax_code_id:
            alasan = alasan_pajak_tolak(tc, arah)
            if alasan:
                bl.galat(alasan[0], 422, f"Baris {n}: {alasan[1]}")
            elif tc:
                t_amt, t_coa, t_kode = hitung_pajak(b.amount, tc), tc.get("coa_id"), tc["code"]
        baris.append({"account_id": lawan, "amount": b.amount, "memo": b.memo, "tax_code_id": UUID(str(b.tax_code_id)) if b.tax_code_id else None,
                      "tax_amount": t_amt, "tax_coa_id": t_coa, "tax_kode": t_kode})
    await periode_terbuka(conn, tid, body.transaction_date, bl)
    from . import kasbank_kunci_rekon as KK  # C3: sesudah pagar lama (urutan galat tak bergeser)
    await KK.tolak_bila_terkunci(conn, tid, a, body.transaction_date, bl)
    s = susun(arah, a["coa_id"], baris, body.description)
    jumlah = Decimal(s["jumlah"])
    if arah == "out":
        if not pratinjau:
            await KT.kunci_kas(conn, tid, a["coa_id"])
            a = await KT.akun(conn, tid, ba_id)
        KT._kas_minus(bl, a, jumlah, await KT.minus_izin(conn, tid))
    hasil.update(akun=a, baris=s["jurnal"], jumlah=int(s["jumlah"]), pajak_total=s["pajak_total"], baris_rinci=s["baris_rinci"],
                 saldo=[KT._saldo(a, jumlah if arah == "in" else -jumlah)])
    return hasil
