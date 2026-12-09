"""Penggajian THR / bonus (flag gelap gaji_thr_v1; BUTUH migrasi V536 — jangan deploy sebelum pemilik GO).
THR (Permenaker 6/2016): masa kerja >= 12 bulan = 1 bulan upah (pendapatan TETAP); 1-11 bulan = upah x bulan/12; < 1 bulan = tidak berhak.
Nominal yang diketik pengguna (input run) menang atas hitungan. Tanpa BPJS dan tanpa potongan kasbon.
PPh 21 (PP 58 + PMK 168): TER atas SELURUH bruto bulan itu dikurangi yang sudah dipotong run lain di bulan yang sama; berlaku dua arah
(THR sesudah gaji, atau gaji sesudah THR). Masa pajak terakhir (Desember/berhenti) tetap lewat hitung setahun yang sudah memuat semua run terbit."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from dateutil.relativedelta import relativedelta

from . import payroll_pph168 as P168

FLAG = "gaji_thr_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
JENIS = {"thr": "THR", "bonus": "Bonus"}
# run TERBIT lain di bulan yang sama; $6 = jenis yang diperhitungkan
SQL_BULAN_LAIN = """SELECT
  COALESCE(SUM(psl.amount) FILTER (WHERE psl.component_type = 'earning' OR psl.component_category = ANY($5::text[])), 0) AS bruto,
  COALESCE(SUM(psl.amount) FILTER (WHERE psl.component_category IN ('pph21', 'pph21_employer')), 0) AS pph21
FROM payroll_slip_lines psl JOIN payroll_runs pr ON pr.id = psl.payroll_id
WHERE psl.tenant_id = $1 AND psl.employee_id = $2::uuid AND pr.tenant_id = $1 AND pr.status = 'posted'
  AND EXTRACT(YEAR FROM pr.period_start) = $3 AND EXTRACT(MONTH FROM pr.period_start) = $4 AND pr.run_type = ANY($6::text[])"""


def bulan_kerja(join_date, pada: date) -> int:
    if not join_date or join_date > pada:
        return 0 if join_date else 12          # tanpa tanggal masuk = dianggap karyawan lama
    r = relativedelta(pada, join_date)
    return r.years * 12 + r.months


def thr_hak(upah_tetap, join_date, pada: date) -> Decimal:
    bulan = min(bulan_kerja(join_date, pada), 12)
    return (Decimal(str(upah_tetap)) * bulan / 12).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


async def bulan_lain(conn, tid: str, employee_id, period_start: date, jenis: tuple) -> tuple:
    r = await conn.fetchrow(SQL_BULAN_LAIN, tid, str(employee_id), period_start.year, period_start.month, list(P168.PREMI_BRUTO), list(jenis))
    return Decimal(str(r["bruto"])), Decimal(str(r["pph21"]))


async def pph_bulan(conn, ptkp_status: str, bruto_kini: Decimal, lain: tuple, year: int) -> Decimal:
    """TER atas total bruto bulan ini - PPh yang sudah dipotong."""
    return await P168.pph_ter(conn, ptkp_status, bruto_kini + lain[0], year) - lain[1]


async def slip(conn, tid: str, jenis: str, employee: dict, upah_tetap, nominal_ketik, period_start: date, period_end: date, ter_year: int) -> dict:
    """Slip THR/bonus berbentuk sama dengan calculate_employee_slip (earnings, deductions, employer_costs, gross, total_deductions, net)."""
    if nominal_ketik is not None:
        nominal = Decimal(str(nominal_ketik)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    elif jenis == "thr":
        nominal = thr_hak(upah_tetap, employee.get("join_date"), period_end)
    else:
        nominal = Decimal("0")
    out = {"employee_id": str(employee["id"]), "employee_name": employee.get("name"), "earnings": [], "deductions": [], "employer_costs": [],
           "gross": 0.0, "total_deductions": 0.0, "net": 0.0}
    if nominal <= 0:
        return out
    out["earnings"].append({"component_id": None, "component_name": JENIS[jenis], "component_type": "earning", "component_category": jenis,
                            "amount": float(nominal), "is_taxable": True, "sort_order": 10})
    lain = await bulan_lain(conn, tid, employee["id"], period_start, ("regular", "thr", "bonus"))
    if P168.masa_terakhir(employee.get("resign_date"), period_start, period_end):
        pph = await P168.pph_masa_terakhir(conn, tid, employee, period_start, nominal, Decimal("0"))
    else:
        pph = await pph_bulan(conn, employee.get("ptkp_status", "TK0"), nominal, lain, ter_year)
    potong = Decimal("0")
    if pph != 0:
        if employee.get("tax_method") == "nett":
            out["employer_costs"].append({"component_name": "PPh 21 ditanggung", "component_type": "employer_cost", "component_category": "pph21_employer",
                                          "amount": float(pph), "sort_order": 210})
        else:
            potong = pph
            out["deductions"].append({"component_id": None, "component_name": "PPh 21" if pph > 0 else "Pengembalian PPh 21", "component_type": "deduction",
                                      "component_category": "pph21", "amount": float(pph), "is_taxable": False, "sort_order": 110})
    out.update(gross=float(nominal), total_deductions=float(potong), net=float(nominal - potong))
    return out


# ---------------------------------------------------------------- pagar urutan terbit
# Run lain (salah satunya THR/bonus) di bulan yang sama dengan karyawan yang sama TERBIT SESUDAH run ini dihitung -> PPh run ini basi.
SQL_BASI = """SELECT o.payroll_number FROM payroll_runs r
JOIN payroll_runs o ON o.tenant_id = r.tenant_id AND o.id <> r.id AND o.status = 'posted'
     AND (o.run_type <> 'regular' OR r.run_type <> 'regular')
     AND date_trunc('month', o.period_start) = date_trunc('month', r.period_start)
WHERE r.tenant_id = $1 AND r.id = $2
  AND o.posted_at > (SELECT min(s.created_at) FROM payroll_slip_lines s WHERE s.payroll_id = r.id AND s.tenant_id = r.tenant_id)
  AND EXISTS (SELECT 1 FROM payroll_run_employees x JOIN payroll_run_employees y ON y.employee_id = x.employee_id
              WHERE x.payroll_id = r.id AND y.payroll_id = o.id)
ORDER BY o.posted_at DESC LIMIT 1"""
SQL_KUNCI_BULAN = ("SELECT pg_advisory_xact_lock(hashtext('PAYROLL_BULAN:' || tenant_id || ':' || to_char(period_start, 'YYYY-MM'))) "
                   "FROM payroll_runs WHERE tenant_id = $1 AND id = $2")


async def run_pendahulu(conn, tid: str, run_id):
    """Nomor run yang membuat hitungan ini basi, atau None."""
    return await conn.fetchval(SQL_BASI, tid, run_id)


async def tolak_bila_basi(conn, tid: str, run_id) -> None:
    nomor = await run_pendahulu(conn, tid, run_id)
    if nomor:
        from .galat_berkode import GalatBerkode
        raise GalatBerkode(409, "GAJI_HITUNG_ULANG", f"Penggajian {nomor} terbit sesudah penggajian ini dihitung, sehingga PPh 21-nya berubah. "
                                                     "Kembalikan ke draf (Tolak), Hitung ulang, lalu ajukan lagi.")
