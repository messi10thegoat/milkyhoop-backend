"""Ekspor daftar karyawan (xlsx|csv; flag gelap karyawan_ekspor_v1). TANPA NIK/NPWP/alamat/telepon/email/tanggal lahir (data pribadi tak diekspor massal).
Karyawan = hasil GET /api/employees dengan saringan yang SAMA (cakupan grup gaji ikut); tiap ekspor dicatat di audit_logs."""
FLAG = "karyawan_ekspor_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_RINCI = ("SELECT employee_code, name, department, position, ptkp_status, employee_type, join_date, bank_name, bank_account_number, payment_method, is_active "
             "FROM employees WHERE tenant_id = $1 AND id = ANY($2::uuid[]) ORDER BY name, employee_code")
KOLOM = ["Kode", "Nama", "Bagian", "Jabatan", "Status PTKP", "Jenis", "Tanggal masuk", "Bank", "Nomor rekening", "Cara bayar", "Aktif"]
JENIS = {"tetap": "Tetap", "tidak_tetap": "Tidak tetap"}
CARA = {"transfer": "Transfer", "cash": "Tunai"}


def tabel(rows) -> tuple:
    from .netral_formula import netral
    baris = []
    for r in rows:
        rek = (r["bank_account_number"] or "").strip()
        cara = r["payment_method"] or ("transfer" if rek else "cash")       # bawaan = sama dengan pembayaran gaji
        baris.append([netral(r["employee_code"], ketat=True), netral(r["name"], ketat=True), netral(r["department"], ketat=True), netral(r["position"], ketat=True),
                      r["ptkp_status"], JENIS.get(r["employee_type"], r["employee_type"]), r["join_date"].isoformat() if r["join_date"] else None,
                      netral(r["bank_name"], ketat=True), netral(rek, ketat=True), CARA.get(cara, cara), "Ya" if r["is_active"] else "Tidak"])
    return KOLOM, baris, [[], ["Jumlah karyawan", len(baris)]]
