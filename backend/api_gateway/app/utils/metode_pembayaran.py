"""Metode pembayaran penerimaan (receive_payments.payment_method) — #29, 24 Sep 2026.

Metode = LABEL (kwitansi, PDF, filter daftar). Jurnal TIDAK membacanya: sisi
Dr memakai akun Kas/Bank. Karena itu satu-satunya sumber yang jujur untuk
metode adalah JENIS akun yang menerima uang, bukan tebakan klien.

Dulu jalur "Catat pembayaran" faktur menerima 'transfer' yang di-hardcode FE
dan memetakan semua selain 'cash' ke 'bank_transfer' -> 16/16 RCV grapgrap ke
akun kas tercatat "Transfer Bank".

Kontrak (GO MASTER 24 Sep):
- Nilai sah: cash | bank_transfer | e_wallet (CHECK V301).
- Klien kosong/null -> diturunkan dari akun. Klien mengirim nilai sah -> dihormati.
- Kosakata lama jalur faktur (transfer/check/other) = BUKAN pilihan pengguna -> diturunkan.
"""

from __future__ import annotations

from typing import Optional
from uuid import UUID

METODE_SAH = ("cash", "bank_transfer", "e_wallet")

# bank_accounts.account_type (CHECK chk_bank_account_type) -> metode.
_METODE_DARI_JENIS = {
    "cash": "cash",
    "petty_cash": "cash",
    "bank": "bank_transfer",
    "e_wallet": "e_wallet",
    "credit_card": "bank_transfer",
}

LABEL_METODE = {
    "cash": "Tunai",
    "bank_transfer": "Transfer Bank",
    "e_wallet": "E-Wallet",
    "giro": "Giro",
    # 5 Okt 2026: nilai metode UANG MUKA (customer_deposits: cash|transfer|check|other) -- label layar method_label.
    # Penerimaan tak terdampak (CHECK receive_payments = cash|bank_transfer|e_wallet).
    "transfer": "Transfer Bank",
    "check": "Cek",
    "other": "Lainnya",
}


def metode_dari_jenis_akun(account_type: Optional[str]) -> str:
    """Jenis akun Kas/Bank -> metode. Tak dikenal / None (akun CoA tanpa
    baris bank_accounts) -> bank_transfer."""
    return _METODE_DARI_JENIS.get((account_type or "").strip().lower(), "bank_transfer")


def label_metode(metode: Optional[str]) -> str:
    """Label Indonesia untuk kwitansi/PDF. Nilai di luar kontrak (data lama)
    tetap diberi label transfer seperti perilaku sebelumnya."""
    return LABEL_METODE.get((metode or "").strip().lower(), "Transfer Bank")


def label_metode_layar(metode: Optional[str]) -> Optional[str]:
    """method_label layar (5 Okt 2026): metode KOSONG -> None, bukan "Transfer Bank". Baris pemakaian uang muka /
    nota kredit di daftar penerimaan tak punya metode bayar; label bawaan membuat mereka menyamar jadi transfer."""
    return label_metode(metode) if (metode or "").strip() else None


def metode_klien_sah(metode: Optional[str]) -> Optional[str]:
    """Nilai klien yang DIHORMATI sebagai override; selain itu None (= turunkan)."""
    m = (metode or "").strip().lower()
    return m if m in METODE_SAH else None


async def jenis_akun_kas_bank(conn, tenant_id, akun_id) -> Optional[str]:
    """account_type bank_accounts untuk id yang bisa berupa bank_accounts.id
    ATAU CoA (bank_accounts.coa_id). None bila tak ada baris bank_accounts."""
    if not akun_id:
        return None
    try:
        aid = akun_id if isinstance(akun_id, UUID) else UUID(str(akun_id))
    except (ValueError, TypeError):
        return None
    return await conn.fetchval(
        """
        SELECT account_type FROM bank_accounts
        WHERE tenant_id = $1 AND (id = $2 OR coa_id = $2)
        ORDER BY (id = $2) DESC
        LIMIT 1
        """,
        tenant_id,
        aid,
    )


async def tentukan_metode(conn, tenant_id, akun_id, metode_klien: Optional[str]) -> str:
    """Override sah klien, atau turunan dari jenis akun."""
    sah = metode_klien_sah(metode_klien)
    if sah:
        return sah
    return metode_dari_jenis_akun(await jenis_akun_kas_bank(conn, tenant_id, akun_id))


# ---------------------------------------------------------------------------------------------------------------------------
# Metode ikut JENIS akun (tiket 12 Des 2026, pola Accurate/QuickBooks: metode terpisah dari akun, tapi pilihannya valid per jenis akun).
# Kas/tunai -> Tunai saja; bank -> Transfer Bank + Giro; e-wallet -> E-Wallet; kartu kredit -> Transfer Bank (turunan lama).
# Validasi (400) hanya di balik flag gelap per tenant: klien lama yang mengirim metode tak cocok tetap diterima sampai flag dinyalakan.
FLAG_METODE_IKUT_AKUN = "metode_bayar_ikut_akun_v1"
METODE_PER_JENIS = {
    "cash": ("cash",),
    "petty_cash": ("cash",),
    "bank": ("bank_transfer", "giro"),
    "e_wallet": ("e_wallet",),
    "credit_card": ("bank_transfer",),
}
JENIS_TEKS = {"cash": "akun kas", "petty_cash": "akun kas kecil", "bank": "akun bank", "e_wallet": "dompet digital", "credit_card": "kartu kredit"}


def daftar_metode(jenis: Optional[str]) -> dict:
    """Pilihan metode untuk satu jenis akun (data server untuk FE). Jenis tak dikenal/None -> semua metode sah + giro, bawaan bank_transfer (perilaku lama)."""
    j = (jenis or "").strip().lower()
    kode = METODE_PER_JENIS.get(j) or ("bank_transfer", "cash", "e_wallet", "giro")
    bawaan = metode_dari_jenis_akun(j) if j in METODE_PER_JENIS else "bank_transfer"
    return {"jenis": j or None, "metode": [{"kode": k, "label": LABEL_METODE[k]} for k in kode], "bawaan": bawaan if bawaan in kode else kode[0],
            "satu_pilihan": len(kode) == 1}


async def periksa_metode_cocok(conn, tenant_id, akun_id, metode_klien: Optional[str]) -> Optional[tuple]:
    """None bila boleh. (kode, pesan) bila flag NYALA, metode dikirim dan tak termasuk pilihan jenis akun. Tanpa flag / tanpa metode / jenis tak dikenal = boleh."""
    m = (metode_klien or "").strip().lower()
    if not m:
        return None
    if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tenant_id, FLAG_METODE_IKUT_AKUN):
        return None
    jenis = await jenis_akun_kas_bank(conn, tenant_id, akun_id)
    boleh = METODE_PER_JENIS.get((jenis or "").strip().lower())
    if boleh is None or m in boleh:
        return None
    return ("METODE_TIDAK_COCOK", f"Metode {LABEL_METODE.get(m, m)} tidak tersedia untuk {JENIS_TEKS.get(jenis, 'akun ini')}. "
                                 f"Pilihan: {', '.join(LABEL_METODE[k] for k in boleh)}.")


# Uang muka (kosakata BERBEDA dari penerimaan: cash|transfer|check|other [vendor: +giro]); peta ikut Accurate (MASTER 12 Des):
# kas -> cash; bank -> transfer/check (bawaan transfer; vendor juga giro); e-wallet/kartu kredit -> transfer.
LABEL_UANG_MUKA = {"cash": "Tunai", "transfer": "Transfer Bank", "check": "Cek", "giro": "Giro", "other": "Lainnya"}
METODE_UANG_MUKA = {
    "pelanggan": {"cash": ("cash",), "petty_cash": ("cash",), "bank": ("transfer", "check"), "e_wallet": ("transfer",), "credit_card": ("transfer",)},
    "vendor": {"cash": ("cash",), "petty_cash": ("cash",), "bank": ("transfer", "check", "giro"), "e_wallet": ("transfer",), "credit_card": ("transfer",)},
}


def daftar_metode_uang_muka(jenis: Optional[str], pihak: str = "pelanggan") -> dict:
    j = (jenis or "").strip().lower()
    peta = METODE_UANG_MUKA[pihak]
    kode = peta.get(j) or ("transfer", "cash", "check") if pihak == "pelanggan" else (peta.get(j) or ("transfer", "cash", "check", "giro"))
    return {"jenis": j or None, "metode": [{"kode": k, "label": LABEL_UANG_MUKA[k]} for k in kode], "bawaan": kode[0], "satu_pilihan": len(kode) == 1}


async def periksa_metode_uang_muka(conn, tenant_id, akun_id, metode_klien: Optional[str], pihak: str = "pelanggan") -> Optional[tuple]:
    """Seperti periksa_metode_cocok tetapi untuk uang muka (kosakata uang muka). Flag SAMA metode_bayar_ikut_akun_v1; 'other' (data lama) tetap diterima."""
    m = (metode_klien or "").strip().lower()
    if not m or m == "other":
        return None
    if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tenant_id, FLAG_METODE_IKUT_AKUN):
        return None
    jenis = await jenis_akun_kas_bank(conn, tenant_id, akun_id)
    boleh = METODE_UANG_MUKA[pihak].get((jenis or "").strip().lower())
    if boleh is None or m in boleh:
        return None
    return ("METODE_TIDAK_COCOK", f"Metode {LABEL_UANG_MUKA.get(m, m)} tidak tersedia untuk {JENIS_TEKS.get(jenis, 'akun ini')}. "
                                 f"Pilihan: {', '.join(LABEL_UANG_MUKA[k] for k in boleh)}.")
