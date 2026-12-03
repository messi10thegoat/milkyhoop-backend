"""L5 Laporan kasbon per karyawan (pola Accurate "Daftar Piutang Karyawan" / "Angsuran Pinjaman per Karyawan" / "History Peminjaman per Karyawan"). READ ONLY.
Sumber SATU: employee_advance_movements (grant +, deduction -, reversal -; amount bertanda). Sisa = SUM(amount) (== GET /balances, == employee_advance_balance()).
  pokok   = Σ amount gerakan TANPA payroll_id (kasbon diberikan + pembalik batal-kasbon)
  dipotong= -Σ amount gerakan DENGAN payroll_id (potongan gaji + pembatalannya)   =>  sisa = pokok - dipotong
Fungsi di sini MURNI (baris SQL -> dict); PAGAR pay-group ada di router (satu pembangun data dipakai layar DAN ekspor).
Tanggal gerakan = journal_date bila ada, selain itu tanggal created_at (ekspresi SAMA dgn _gerakan)."""
from datetime import date
from decimal import Decimal

from .teks_giro_anggaran import uang_text

SQL_GERAKAN = """SELECT m.id, m.advance_id, a.advance_number, a.status, a.granted_date, m.employee_id, e.name AS employee_name,
       m.movement_type, m.amount, m.payroll_id, m.created_at, pr.payroll_number,
       COALESCE(je.journal_date, m.created_at::date) AS tgl
FROM employee_advance_movements m
JOIN employee_advances a ON a.id = m.advance_id AND a.tenant_id = m.tenant_id
LEFT JOIN employees e ON e.id = m.employee_id AND e.tenant_id = m.tenant_id
LEFT JOIN payroll_runs pr ON pr.id = m.payroll_id AND pr.tenant_id = m.tenant_id
LEFT JOIN journal_entries je ON je.id = m.journal_id AND je.tenant_id = m.tenant_id
WHERE m.tenant_id = $1{extra}
ORDER BY e.name NULLS LAST, m.employee_id, COALESCE(je.journal_date, m.created_at::date), m.created_at, m.id"""


def _d(x) -> Decimal:
    return Decimal(str(x))


def _tgl(r) -> date:
    t = r["tgl"]
    return t if isinstance(t, date) else date.fromisoformat(str(t))


def _jenis(r) -> str:
    if r["movement_type"] == "grant":
        return "kasbon"
    if r["payroll_id"]:
        return "potongan" if r["movement_type"] == "deduction" else "potongan_batal"
    return "kasbon_batal"


def susun_piutang(rows: list, per_tanggal: date) -> dict:
    """R1. Per karyawan yang sisanya <> 0 pada per_tanggal (sama dgn /balances: HAVING SUM <> 0). Σ sisa == Σ /balances bila per_tanggal >= hari ini."""
    per: dict = {}
    for r in rows:
        if _tgl(r) > per_tanggal:
            continue
        e = per.setdefault(str(r["employee_id"]), {"employee_id": str(r["employee_id"]), "nama": r["employee_name"], "pokok": Decimal(0), "dipotong": Decimal(0),
                                                   "sisa": Decimal(0), "_adv": {}})
        a = _d(r["amount"])
        if r["payroll_id"]:
            e["dipotong"] -= a
        else:
            e["pokok"] += a
        e["sisa"] += a
        e["_adv"][str(r["advance_id"])] = e["_adv"].get(str(r["advance_id"]), Decimal(0)) + a
    out = []
    for e in per.values():
        if e["sisa"] == 0:
            continue
        o = {k: e[k] for k in ("employee_id", "nama", "pokok", "dipotong", "sisa")}
        o["jumlah_kasbon"] = sum(1 for v in e["_adv"].values() if v != 0)
        for k in ("pokok", "dipotong", "sisa"):
            o[k + "_text"] = uang_text(o[k])
        out.append(o)
    out.sort(key=lambda x: (-x["sisa"], x["nama"] or ""))
    tot = {k: sum((o[k] for o in out), Decimal(0)) for k in ("pokok", "dipotong", "sisa")}
    return {"per_tanggal": str(per_tanggal), "jumlah_karyawan": len(out), **tot, **{k + "_text": uang_text(v) for k, v in tot.items()}, "karyawan": out}


def susun_angsuran(rows: list, date_from: date, date_to: date) -> dict:
    """R2. Baris gerakan BER-payroll (potongan gaji / pembatalannya) dalam periode; `sisa_sesudah` = saldo kasbon itu sesudah gerakan (dihitung dari SEMUA gerakannya, bukan hanya periode).
    jumlah: potongan POSITIF, pembatalan potongan NEGATIF; total = neto potongan."""
    saldo: dict = {}
    per: dict = {}
    for r in rows:
        a = _d(r["amount"])
        saldo[str(r["advance_id"])] = saldo.get(str(r["advance_id"]), Decimal(0)) + a
        if not r["payroll_id"] or not (date_from <= _tgl(r) <= date_to):
            continue
        e = per.setdefault(str(r["employee_id"]), {"employee_id": str(r["employee_id"]), "nama": r["employee_name"], "total": Decimal(0), "baris": []})
        j = -a
        e["total"] += j
        sisa = saldo[str(r["advance_id"])]
        e["baris"].append({"tanggal": str(_tgl(r)), "nomor_kasbon": r["advance_number"], "nomor_gaji": r["payroll_number"], "jenis": _jenis(r), "jumlah": j,
                           "jumlah_text": uang_text(j), "sisa_sesudah": sisa, "sisa_sesudah_text": uang_text(sisa)})
    out = list(per.values())
    for e in out:
        e["total_text"] = uang_text(e["total"])
        e["jumlah_baris"] = len(e["baris"])
    total = sum((e["total"] for e in out), Decimal(0))
    return {"periode": {"date_from": str(date_from), "date_to": str(date_to)}, "total": total, "total_text": uang_text(total), "karyawan": out}


def susun_history(rows: list) -> dict:
    """R3 (satu karyawan, baris sudah tersaring pagar). Semua gerakan lintas kasbon berurut waktu + saldo berjalan; sisa_akhir == sisa R1 karyawan itu (per hari ini)."""
    saldo = Decimal(0)
    kasbon: dict = {}
    baris = []
    for r in rows:
        a = _d(r["amount"])
        saldo += a
        k = kasbon.setdefault(str(r["advance_id"]), {"advance_id": str(r["advance_id"]), "nomor": r["advance_number"], "tanggal": str(r["granted_date"]), "status": r["status"],
                                                      "pokok": Decimal(0), "sisa": Decimal(0)})
        k["sisa"] += a
        if not r["payroll_id"] and r["movement_type"] == "grant":
            k["pokok"] += a
        baris.append({"tanggal": str(_tgl(r)), "nomor_kasbon": r["advance_number"], "nomor_gaji": r["payroll_number"], "jenis": _jenis(r), "jumlah": a,
                      "jumlah_text": uang_text(a), "saldo": saldo, "saldo_text": uang_text(saldo)})
    for k in kasbon.values():
        k["pokok_text"], k["sisa_text"] = uang_text(k["pokok"]), uang_text(k["sisa"])
    nama = rows[0]["employee_name"] if rows else None
    return {"employee_id": str(rows[0]["employee_id"]) if rows else None, "nama": nama, "sisa_akhir": saldo, "sisa_akhir_text": uang_text(saldo),
            "kasbon": list(kasbon.values()), "baris": baris}


def tabel_piutang(lap: dict, presisi: int) -> tuple:
    from . import teks_galat as tg
    from .ekspor_laporan_persediaan import A
    u = lambda x: tg.angka_laporan(x, presisi)  # noqa: E731
    kolom = ["Karyawan", "Jumlah kasbon", "Pokok", "Dipotong", "Sisa"]
    baris = [[o["nama"] or "", o["jumlah_kasbon"], A(u(o["pokok"]), o["pokok"]), A(u(o["dipotong"]), o["dipotong"]), A(u(o["sisa"]), o["sisa"])] for o in lap["karyawan"]]
    return kolom, baris, [[], ["Laporan", "Daftar Piutang Karyawan"], ["Per tanggal", lap["per_tanggal"]], ["Total sisa", u(lap["sisa"])]]


def tabel_angsuran(lap: dict, presisi: int) -> tuple:
    from . import teks_galat as tg
    from .ekspor_laporan_persediaan import A
    u = lambda x: tg.angka_laporan(x, presisi)  # noqa: E731
    kolom = ["Karyawan", "Tanggal", "Kasbon", "Gaji", "Jenis", "Jumlah", "Sisa sesudahnya"]
    baris = [[e["nama"] or "", b["tanggal"], b["nomor_kasbon"] or "", b["nomor_gaji"] or "", b["jenis"], A(u(b["jumlah"]), b["jumlah"]),
              A(u(b["sisa_sesudah"]), b["sisa_sesudah"])] for e in lap["karyawan"] for b in e["baris"]]
    return kolom, baris, [[], ["Laporan", "Angsuran Pinjaman per Karyawan"], ["Total potongan neto", u(lap["total"])]]


def tabel_history(lap: dict, presisi: int) -> tuple:
    from . import teks_galat as tg
    from .ekspor_laporan_persediaan import A
    u = lambda x: tg.angka_laporan(x, presisi)  # noqa: E731
    kolom = ["Tanggal", "Kasbon", "Gaji", "Jenis", "Jumlah", "Saldo"]
    baris = [[b["tanggal"], b["nomor_kasbon"] or "", b["nomor_gaji"] or "", b["jenis"], A(u(b["jumlah"]), b["jumlah"]), A(u(b["saldo"]), b["saldo"])] for b in lap["baris"]]
    return kolom, baris, [[], ["Laporan", "History Peminjaman per Karyawan"], ["Karyawan", lap["nama"] or ""], ["Sisa akhir", u(lap["sisa_akhir"])]]
