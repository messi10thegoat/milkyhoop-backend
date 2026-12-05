"""Slip gaji: pengelompokan baris payroll_slip_lines per karyawan (SATU sumber untuk JSON /slips dan PDF /slips/pdf)."""

FLAG = "gaji_slip_pdf_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"


def susun_slip(lines) -> list:
    """MURNI. Baris (urut nama, sort_order) -> daftar slip per karyawan; bersih = pendapatan - potongan
    (iuran perusahaan hanya informasi)."""
    slips = {}
    for line in lines:
        eid = str(line["employee_id"])
        if eid not in slips:
            slips[eid] = {
                "employee_id": eid,
                "employee_name": line["employee_name"],
                "employee_code": line["employee_code"],
                "position": line["position"],
                "department": line["department"],
                "npwp": line["npwp"],
                "nik": line["nik"],
                "earnings": [],
                "deductions": [],
                "employer_costs": [],
                "gross": 0,
                "total_deductions": 0,
                "net": 0,
            }
        entry = {
            "component_name": line["component_name"],
            "component_category": line["component_category"],
            "component_type": line["component_type"],
            "amount": float(line["amount"]),
            # V282/V285: qty x rate + borongan piece detail. NULL for flat/fixed lines.
            "quantity": float(line["quantity"]) if line["quantity"] is not None else None,
            "rate": float(line["rate"]) if line["rate"] is not None else None,
            "job_reference": line["job_reference"],
            "work_order_id": str(line["work_order_id"]) if line["work_order_id"] is not None else None,
            # unit hint: 'daily'->hari, 'hourly'/'overtime'->jam, else/NULL (borongan/flat)->bare x
            "calculation_method": line["calculation_method"],
        }
        if line["component_type"] == "earning":
            slips[eid]["earnings"].append(entry)
            slips[eid]["gross"] += float(line["amount"])
        elif line["component_type"] == "deduction":
            slips[eid]["deductions"].append(entry)
            slips[eid]["total_deductions"] += float(line["amount"])
        elif line["component_type"] == "employer_cost":
            slips[eid]["employer_costs"].append(entry)

    for s in slips.values():
        s["net"] = s["gross"] - s["total_deductions"]

    return list(slips.values())
