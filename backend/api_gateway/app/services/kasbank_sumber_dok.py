"""Daftar mutasi rekening: reference_id untuk gaji & pengembalian dana = id BARIS pembayaran/refund, bukan dokumen -> dokumen_sumber
{tipe, id, nomor} supaya FE bisa membuka dokumennya. BACA SAJA, satu kueri per jenis per halaman; tenant eksplisit di kedua tabel."""

# reference_type (huruf kecil) -> (tipe dokumen, SQL id_referensi -> id dokumen + nomor)
SUMBER = {
    "payroll_payment": ("payroll_run", "SELECT x.id AS ref, d.id, d.payroll_number AS nomor FROM payroll_payments x JOIN payroll_runs d "
                        "ON d.id = x.payroll_id AND d.tenant_id = x.tenant_id WHERE x.tenant_id = $1 AND x.id = ANY($2::uuid[])"),
    "vendor_credit_refund": ("vendor_credit", "SELECT x.id AS ref, d.id, d.credit_number AS nomor FROM vendor_credit_refunds x JOIN vendor_credits d "
                             "ON d.id = x.vendor_credit_id AND d.tenant_id = x.tenant_id WHERE x.tenant_id = $1 AND x.id = ANY($2::uuid[])"),
    "credit_note_refund": ("credit_note", "SELECT x.id AS ref, d.id, d.credit_note_number AS nomor FROM credit_note_refunds x JOIN credit_notes d "
                           "ON d.id = x.credit_note_id AND d.tenant_id = x.tenant_id WHERE x.tenant_id = $1 AND x.id = ANY($2::uuid[])"),
}


async def hitung(conn, tid: str, rows) -> dict:
    """id mutasi (str) -> {tipe, id, nomor}; hanya baris berjenis di atas yang dokumennya ditemukan."""
    per_jenis = {}
    for r in rows:
        j = str(r["reference_type"] or "").lower()
        if j in SUMBER and r["reference_id"]:
            per_jenis.setdefault(j, []).append(r)
    hasil = {}
    for j, baris in per_jenis.items():
        tipe, sql = SUMBER[j]
        peta = {str(d["ref"]): {"tipe": tipe, "id": str(d["id"]), "nomor": d["nomor"]}
                for d in await conn.fetch(sql, tid, [r["reference_id"] for r in baris])}
        for r in baris:
            if str(r["reference_id"]) in peta:
                hasil[str(r["id"])] = peta[str(r["reference_id"])]
    return hasil
