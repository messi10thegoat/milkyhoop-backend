"""Ekspor rekap tahunan + pembayaran gaji (xlsx|csv; flag gelap gaji_ekspor_laporan_v1). BACA saja: data = hasil handler JSON-nya (cakupan grup gaji sama)."""
from .ekspor_laporan_persediaan import A

FLAG = "gaji_ekspor_laporan_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
UANG = ("pendapatan", "potongan", "pph21", "bpjs_karyawan", "bpjs_perusahaan", "pph21_perusahaan", "bersih")
JENIS = {"salary": "Gaji", "pph21": "PPh 21", "bpjs": "BPJS"}


def tabel_rekap(d: dict) -> tuple:
    kolom = ["Karyawan", "Kode", "Jumlah penggajian", "Pendapatan", "Potongan", "PPh 21", "BPJS karyawan", "BPJS perusahaan", "PPh 21 ditanggung", "Bersih"]
    baris = [[x["name"], x["employee_code"], x["jumlah_run"]] + [A(x[f"{k}_text"], x[k]) for k in UANG] for x in d["karyawan"]]
    t = d["total"]
    bawah = [[], ["Total", None, None] + [t[f"{k}_text"] for k in UANG], ["Tahun", d["tahun"]]]
    return kolom, baris, bawah


def tabel_pembayaran(data: list, total_text: str) -> tuple:
    kolom = ["Tanggal bayar", "Jenis", "Penggajian", "Periode mulai", "Periode akhir", "Dibayar dari", "Jumlah", "Referensi", "Catatan"]
    baris = [[x["payment_date"], JENIS.get(x["payment_type"], x["payment_type"]), x["payroll_number"], x["period_start"], x["period_end"], x["bank_nama"],
              A(x["amount_text"], x["amount"]), x["reference_number"], x["notes"]] for x in data]
    return kolom, baris, [[], ["Total", None, None, None, None, None, total_text], ["Jumlah pembayaran", len(baris)]]
