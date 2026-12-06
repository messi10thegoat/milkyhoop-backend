"""PPh 21 menurut PP 58/2023 + PMK 168/2023 — flag gelap `gaji_pph21_pmk168_v1` (mati = hitungan lama persis).
Beda dari lama: (1) bruto pajak + premi BPJS Kes/JKK/JKM perusahaan; (2) kategori TER K0=A, K2=B, KIx mengikuti Kx; batas lapisan TER "sampai dengan";
(3) masa pajak terakhir = Desember ATAU bulan berhenti; (4) biaya jabatan maks 500.000 x bulan bekerja; (5) iuran JP+JHT karyawan mengurangi;
(6) PKP dibulatkan ke bawah ribuan; (7) lebih potong menjadi angka NEGATIF (dikembalikan), pola Accurate."""
from datetime import date
from decimal import Decimal, ROUND_FLOOR
from typing import Optional

FLAG = "gaji_pph21_pmk168_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"

KATEGORI = {"TK0": "A", "TK1": "A", "K0": "A", "TK2": "B", "TK3": "B", "K1": "B", "K2": "B", "K3": "C"}
PREMI_BRUTO = ("bpjs_kes_er", "bpjs_jkk", "bpjs_jkm")

# Tabel ter_rates 2024 = Lampiran PP 58/2023 sejak migrasi V528 (V129 menanam tarif salah di atas 12,05-12,5 jt).
SQL_TARIF_TER = """SELECT rate FROM ter_rates
WHERE category = $1 AND effective_year = $2 AND income_from < $3 AND (income_to IS NULL OR income_to >= $3)
ORDER BY income_from DESC LIMIT 1"""

# Seluruh penggajian TERBIT tahun itu s.d. bulan berjalan (termasuk run lain di bulan yang sama; run yang dihitung masih draf).
SQL_YTD = """SELECT
  COALESCE(SUM(psl.amount) FILTER (WHERE psl.component_type = 'earning' OR psl.component_category = ANY($5::text[])), 0) AS bruto,
  COALESCE(SUM(psl.amount) FILTER (WHERE psl.component_category IN ('pph21', 'pph21_employer')), 0) AS pph21,
  COALESCE(SUM(psl.amount) FILTER (WHERE psl.component_category IN ('bpjs_jp_ee', 'bpjs_jht_ee')), 0) AS iuran,
  COALESCE(array_agg(DISTINCT EXTRACT(MONTH FROM pr.period_start)::int), '{}') AS bulan
FROM payroll_slip_lines psl JOIN payroll_runs pr ON pr.id = psl.payroll_id
WHERE psl.tenant_id = $1 AND psl.employee_id = $2::uuid AND pr.status = 'posted'
  AND EXTRACT(YEAR FROM pr.period_start) = $3 AND EXTRACT(MONTH FROM pr.period_start) <= $4"""


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


def status_potong(ptkp_status: Optional[str]) -> str:
    """KI (penghasilan istri digabung) hanya untuk SPT tahunan; pemotongan memakai K yang setara."""
    s = ptkp_status or "TK0"
    return "K" + s[2:] if s.startswith("KI") else s


def masa_terakhir(resign_date: Optional[date], period_start: date, period_end: date) -> bool:
    return period_start.month == 12 or bool(resign_date and period_start <= resign_date <= period_end)


async def pph_ter(conn, ptkp_status: str, bruto: Decimal, year: int) -> Decimal:
    r = await conn.fetchrow(SQL_TARIF_TER, KATEGORI.get(status_potong(ptkp_status), "A"), year, bruto)
    tarif = Decimal(str(r["rate"])) if r else Decimal("0")
    return (bruto * tarif).quantize(Decimal("1"), rounding=ROUND_FLOOR)


def neto_setahun(bruto: Decimal, iuran: Decimal, bulan_bekerja: int) -> Decimal:
    jabatan = min(bruto * Decimal("0.05"), Decimal("500000") * bulan_bekerja)
    return bruto - jabatan - iuran


def pkp_bulat(neto: Decimal, ptkp: Decimal) -> Decimal:
    return (max(neto - ptkp, Decimal("0")) / 1000).to_integral_value(rounding=ROUND_FLOOR) * 1000


async def pph_masa_terakhir(conn, tid: str, employee: dict, period_start: date, bruto_kini: Decimal, iuran_kini: Decimal) -> Decimal:
    """PPh setahun dikurangi yang sudah dipotong. NEGATIF = lebih potong, dikembalikan."""
    from .payroll_calc import calc_pasal17, get_ptkp_amount
    r = await conn.fetchrow(SQL_YTD, tid, str(employee["id"]), period_start.year, period_start.month, list(PREMI_BRUTO))
    bulan = set(r["bulan"] or []) | {period_start.month}
    neto = neto_setahun(Decimal(str(r["bruto"])) + bruto_kini, Decimal(str(r["iuran"])) + iuran_kini, len(bulan))
    ptkp = await get_ptkp_amount(conn, status_potong(employee.get("ptkp_status")))
    terutang = (await calc_pasal17(conn, pkp_bulat(neto, ptkp))).quantize(Decimal("1"), rounding=ROUND_FLOOR)
    return terutang - Decimal(str(r["pph21"]))
