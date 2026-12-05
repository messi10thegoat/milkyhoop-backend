"""Rekap bulanan gaji dari run TERBIT (status 'posted'): SEMUA run yang period_start-nya di bulan itu (dulu LIMIT 1: run kedua hilang),
dan rincian per komponen (Accurate: Rincian Gaji per Bulan, kolom per komponen) untuk layar + ekspor. BACA saja."""
from .teks_giro_anggaran import uang_text

FLAG_RINCIAN = "gaji_rincian_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"

SQL_RUN = """SELECT id, payroll_number, employee_count FROM payroll_runs
WHERE tenant_id = $1 AND EXTRACT(YEAR FROM period_start) = $2 AND EXTRACT(MONTH FROM period_start) = $3 AND status = 'posted'
ORDER BY period_start, payroll_number"""

SQL_KARYAWAN = """SELECT e.name, e.employee_code, e.position, e.department,
       SUM(CASE WHEN psl.component_type = 'earning' THEN psl.amount ELSE 0 END) as gross,
       SUM(CASE WHEN psl.component_type = 'deduction' THEN psl.amount ELSE 0 END) as deductions,
       SUM(CASE WHEN psl.component_category = 'pph21' THEN psl.amount ELSE 0 END) as pph21,
       SUM(CASE WHEN psl.component_type = 'employer_cost' THEN psl.amount ELSE 0 END) as employer_cost
FROM payroll_slip_lines psl
JOIN employees e ON e.id = psl.employee_id AND e.tenant_id = $1
WHERE psl.tenant_id = $1 AND psl.payroll_id = ANY($2::uuid[]){saring}
GROUP BY e.id, e.name, e.employee_code, e.position, e.department
ORDER BY e.name"""

SQL_TOTAL = """SELECT SUM(CASE WHEN psl.component_type = 'earning' THEN psl.amount ELSE 0 END) as total_gross,
       SUM(CASE WHEN psl.component_type = 'deduction' THEN psl.amount ELSE 0 END) as total_deductions,
       SUM(CASE WHEN psl.component_category = 'pph21' THEN psl.amount ELSE 0 END) as total_pph21,
       SUM(CASE WHEN psl.component_type = 'employer_cost' THEN psl.amount ELSE 0 END) as total_employer_cost,
       COUNT(DISTINCT psl.employee_id) as jumlah_karyawan
FROM payroll_slip_lines psl
JOIN employees e ON e.id = psl.employee_id AND e.tenant_id = $1
WHERE psl.tenant_id = $1 AND psl.payroll_id = ANY($2::uuid[]){saring}"""

SQL_KOMPONEN = """SELECT e.id AS employee_id, e.name, e.employee_code, psl.component_type, psl.component_name,
       MIN(psl.sort_order) AS urut, SUM(psl.amount) AS jumlah
FROM payroll_slip_lines psl
JOIN employees e ON e.id = psl.employee_id AND e.tenant_id = $1
WHERE psl.tenant_id = $1 AND psl.payroll_id = ANY($2::uuid[]){saring}
GROUP BY e.id, e.name, e.employee_code, psl.component_type, psl.component_name
ORDER BY e.name, e.id"""

SARING = " AND e.pay_group_id = ANY($3::uuid[])"
URUT_JENIS = {"earning": 0, "deduction": 1, "employer_cost": 2}


def _int(x):
    return int(round(float(x or 0)))


def susun_rincian(rows, year: int, month: int) -> dict:
    """MURNI. Baris SQL_KOMPONEN -> kolom (komponen, urut pendapatan/potongan/iuran perusahaan) + baris per karyawan + total.
    bersih = pendapatan - potongan; iuran perusahaan tidak mengurangi."""
    kolom = {}
    for r in rows:
        k = (r["component_type"], r["component_name"])
        urut = (URUT_JENIS.get(k[0], 9), r["urut"] or 0, k[1])
        kolom[k] = min(kolom.get(k, urut), urut)
    kunci = sorted(kolom, key=kolom.get)
    idx = {k: f"k{i}" for i, k in enumerate(kunci)}
    orang = {}
    for r in rows:
        eid = str(r["employee_id"])
        o = orang.setdefault(eid, {"employee_id": eid, "name": r["name"], "employee_code": r["employee_code"], "nilai": {v: 0 for v in idx.values()},
                                   "pendapatan": 0, "potongan": 0, "iuran_perusahaan": 0})
        n = _int(r["jumlah"])
        o["nilai"][idx[(r["component_type"], r["component_name"])]] += n
        medan = {"earning": "pendapatan", "deduction": "potongan", "employer_cost": "iuran_perusahaan"}.get(r["component_type"])
        if medan:
            o[medan] += n
    data = list(orang.values())
    ringkas = ("pendapatan", "potongan", "bersih", "iuran_perusahaan")
    for o in data:
        o["bersih"] = o["pendapatan"] - o["potongan"]
        o["nilai_text"] = {k: uang_text(v) for k, v in o["nilai"].items()}
        o.update({f"{m}_text": uang_text(o[m]) for m in ringkas})
    total = {m: sum(o[m] for o in data) for m in ringkas}
    total["nilai"] = {v: sum(o["nilai"][v] for o in data) for v in idx.values()}
    total["nilai_text"] = {k: uang_text(v) for k, v in total["nilai"].items()}
    total.update({f"{m}_text": uang_text(total[m]) for m in ringkas})
    return {"periode": f"{year}-{month:02d}", "jumlah_karyawan": len(data),
            "kolom": [{"key": idx[k], "nama": k[1], "jenis": k[0]} for k in kunci], "karyawan": data, "total": total}


def tabel_rincian(lap: dict) -> tuple:
    """(kolom, baris, bawah) untuk ekspor; angka = angka layar yang sama."""
    from .ekspor_laporan_persediaan import A
    iur = {"employer_cost": " (perusahaan)", "deduction": " (potongan)"}
    kolom = ["Karyawan", "Kode"] + [k["nama"] + iur.get(k["jenis"], "") for k in lap["kolom"]] + ["Total pendapatan", "Total potongan", "Gaji bersih", "Total iuran perusahaan"]
    def satu(o, a, b):
        return [a, b] + [A(o["nilai_text"][k["key"]], o["nilai"][k["key"]]) for k in lap["kolom"]] + [
            A(o[f"{m}_text"], o[m]) for m in ("pendapatan", "potongan", "bersih", "iuran_perusahaan")]
    baris = [satu(o, o["name"], o["employee_code"] or "") for o in lap["karyawan"]]
    if lap["karyawan"]:
        baris.append(satu(lap["total"], "Total", ""))
    bawah = [[], ["Laporan", "Rincian Gaji per Bulan"], ["Periode", lap["periode"]], ["Jumlah karyawan", lap["jumlah_karyawan"]]]
    return kolom, baris, bawah
