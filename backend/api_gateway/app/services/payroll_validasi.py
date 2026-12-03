"""BG-3 + BG-5 (4 Des 2026): validasi gaji yang sebelumnya DIAM — di balik flag gelap `gaji_validasi_v1` (mati = perilaku lama persis).
BG-3: catatan potong PPh21 ikut void run; posting run ber-PPh21 tanpa tax_code pph21 aktif = galat berkode (dulu catatan dilewati diam).
BG-5: PUT /bpjs divalidasi (komponen, tarif 0..100, plafon >= 0 atau kosong, tanggal efektif tak mundur ke periode yang sudah terbit);
TER: tahun dari periode (bukan 2024 tetap) dan galat bila tabel TER tahun itu kosong (dulu PPh 0 diam)."""
from datetime import date
from decimal import Decimal, InvalidOperation

from .galat_berkode import GalatBerkode

FLAG = "gaji_validasi_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_KODE_PPH = "SELECT id FROM tax_codes WHERE tenant_id = $1 AND tax_type = 'pph21' AND is_active = true LIMIT 1"
SQL_VOID_CATATAN = ("UPDATE withholding_tax_records SET status = 'void', updated_at = now() "
                    "WHERE tenant_id = $1 AND document_type = 'PAYROLL' AND document_id = $2 AND status <> 'void'")
SQL_TERBIT_TERAKHIR = "SELECT MAX(period_end) FROM payroll_runs WHERE tenant_id = $1 AND status = 'posted'"
SQL_TER_ADA = "SELECT EXISTS (SELECT 1 FROM ter_rates WHERE effective_year = $1)"
KOMPONEN = ("kes", "jht", "jp", "jkk", "jkm")


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


async def tolak_bila_tanpa_kode_pph(conn, tid: str) -> None:
    if not await conn.fetchrow(SQL_KODE_PPH, tid):
        raise GalatBerkode(422, "KODE_PAJAK_PPH21_TIDAK_ADA",
                           "Run ini memotong PPh 21 tetapi usaha belum punya kode pajak PPh 21 yang aktif, jadi catatan potong tidak bisa dibuat. "
                           "Aktifkan kode pajak PPh 21 di Pengaturan Pajak, lalu terbitkan lagi.")


def _angka(v):
    try:
        return Decimal(str(v))
    except (InvalidOperation, ValueError, TypeError):
        return None


def periksa_bpjs(configs) -> list:
    """MURNI. -> daftar pesan galat (kosong = sah). Tiap baris: component dalam KOMPONEN, employer_rate & employee_rate 0..100,
    ceiling_amount kosong atau >= 0 (0 = tanpa plafon, dipertahankan), effective_date tanggal sah."""
    out = []
    if not configs:
        return ["Daftar konfigurasi BPJS kosong."]
    for i, c in enumerate(configs, 1):
        k = f"Baris {i}"
        if str(c.get("component", "")).lower() not in KOMPONEN:
            out.append(f"{k}: komponen harus salah satu dari {', '.join(x.upper() for x in KOMPONEN)}.")
        for f, nama in (("employer_rate", "tarif perusahaan"), ("employee_rate", "tarif karyawan")):
            n = _angka(c.get(f))
            if n is None or n < 0 or n > 100:
                out.append(f"{k}: {nama} harus angka 0 sampai 100 (persen).")
        if c.get("ceiling_amount") is not None:
            n = _angka(c["ceiling_amount"])
            if n is None or n < 0:
                out.append(f"{k}: plafon tidak boleh negatif.")
        try:
            tgl = c["effective_date"] if isinstance(c.get("effective_date"), date) else date.fromisoformat(str(c.get("effective_date")))
            if not isinstance(tgl, date):
                raise ValueError
        except (ValueError, TypeError):
            out.append(f"{k}: tanggal efektif tidak valid (format YYYY-MM-DD).")
    return out


def tanggal_efektif(c) -> date:
    return c["effective_date"] if isinstance(c["effective_date"], date) else date.fromisoformat(str(c["effective_date"]))


async def validasi_bpjs(conn, tid: str, configs) -> None:
    salah = periksa_bpjs(configs)
    if salah:
        raise GalatBerkode(422, "BPJS_TIDAK_VALID", "Konfigurasi BPJS tidak valid: " + " ".join(salah))
    terakhir = await conn.fetchval(SQL_TERBIT_TERAKHIR, tid)
    if terakhir:
        mundur = sorted({tanggal_efektif(c) for c in configs if tanggal_efektif(c) <= terakhir})
        if mundur:
            raise GalatBerkode(422, "BPJS_EFEKTIF_MUNDUR",
                               f"Tanggal efektif {mundur[0].isoformat()} jatuh di periode yang sudah terbit (s.d. {terakhir.isoformat()}). "
                               "Pakai tanggal efektif sesudah periode terakhir yang terbit.")


async def tolak_bila_ter_kosong(conn, tahun: int) -> None:
    if (await conn.fetchval(SQL_TER_ADA, tahun)) is not True:
        raise GalatBerkode(422, "TER_TAHUN_KOSONG",
                           f"Tabel tarif efektif (TER) PPh 21 untuk tahun {tahun} belum diisi, jadi PPh 21 tidak bisa dihitung. Isi tabel TER tahun itu dulu.")
