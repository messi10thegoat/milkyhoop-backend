"""G9: flag gelap kasbank_proyeksi_efektif_v1 -- saldo awal proyeksi arus kas memakai jurnal EFEKTIF (POSTED + is_effective_journal), sama dengan /balance Kas&Bank.
Flag mati = perilaku lama persis (POSTED saja). Tanpa migrasi."""
from datetime import date, timedelta
from decimal import Decimal

from .teks_galat import rp

_SEN = Decimal("0.01")
FLAG = "kasbank_proyeksi_efektif_v1"


async def proyeksi_efektif_aktif(conn, tid: str) -> bool:
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG)) is True


# ---------------------------------------------------------------- SQL bersama (dipindah dari routers/dashboard.py; SATU definisi)
SQL_SALDO = """
                SELECT
                    COALESCE(SUM(b.debit_balance - b.credit_balance), 0) as total_balance
                FROM chart_of_accounts c
                LEFT JOIN (
                    SELECT
                        jl.account_id,
                        COALESCE(SUM(jl.debit), 0) as debit_balance,
                        COALESCE(SUM(jl.credit), 0) as credit_balance
                    FROM journal_lines jl
                    JOIN journal_entries je ON je.id = jl.journal_id
                    WHERE je.status = 'POSTED'
                      {efektif}
                    GROUP BY jl.account_id
                ) b ON b.account_id = c.id
                WHERE c.tenant_id = $1
                  AND c.account_code LIKE '1-1%'
                  AND (c.account_code LIKE '1-101%' OR c.account_code LIKE '1-102%')
            """

SQL_AP_CTE = """
                WITH ap_journal_outstanding AS (
                    SELECT
                        b.id as bill_id,
                        b.invoice_number,
                        b.vendor_name,
                        b.due_date,
                        b.status,
                        b.status_v2,
                        COALESCE((
                            SELECT SUM(jl2.credit)
                            FROM journal_lines jl2
                            JOIN journal_entries je2 ON je2.id = jl2.journal_id
                            JOIN chart_of_accounts coa2 ON coa2.id = jl2.account_id
                            WHERE je2.source_id = b.id
                              AND je2.source_type = 'BILL'
                              AND je2.tenant_id = $1
                              AND je2.status = 'POSTED'
                              AND coa2.account_code LIKE '2-101%%'
                        ), 0) as bill_credit,
                        COALESCE((
                            SELECT SUM(bpa.amount_applied)
                            FROM bill_payment_allocations bpa
                            JOIN bill_payments_v2 bpv2 ON bpv2.id = bpa.payment_id
                            WHERE bpa.bill_id = b.id
                              AND bpv2.tenant_id = $1
                              AND bpv2.status = 'posted'
                              AND bpv2.journal_id IS NOT NULL
                        ), 0) as payment_debit,
                        COALESCE((
                            SELECT SUM(jl2.debit)
                            FROM journal_lines jl2
                            JOIN journal_entries je2 ON je2.id = jl2.journal_id
                            JOIN chart_of_accounts coa2 ON coa2.id = jl2.account_id
                            WHERE je2.source_id = b.id
                              AND je2.source_type = 'ADJUSTMENT'
                              AND je2.tenant_id = $1
                              AND je2.status = 'POSTED'
                              AND coa2.account_code LIKE '2-101%%'
                        ), 0) as adjustment_debit
                    FROM bills b
                    WHERE b.tenant_id = $1
                      AND b.status_v2 NOT IN ('draft', 'void', 'paid')
                ),
                ap_with_outstanding AS (
                    SELECT *,
                        (bill_credit - payment_debit - adjustment_debit) as outstanding
                    FROM ap_journal_outstanding
                    WHERE (bill_credit - payment_debit - adjustment_debit) > 0
                )
"""

# ---------------------------------------------------------------- rincian + horizon (5 Des 2026, butir paritas #21; ala Accurate/QuickBooks)
FLAG_RINCI = "kasbank_proyeksi_rinci_v1"

# Rentang inklusif $2..$3. Piutang = compute_ar_outstanding (sumber tunggal); utang = CTE jurnal yang sama dengan proyeksi 7 hari.
SQL_PIUTANG = """
SELECT invoice_id AS id, invoice_number AS nomor, customer_name AS pihak, due_date, outstanding
FROM compute_ar_outstanding($1)
WHERE outstanding > 0 AND due_date <= $2::date
ORDER BY due_date, invoice_number
"""

SQL_UTANG = SQL_AP_CTE + """
SELECT bill_id AS id, invoice_number AS nomor, vendor_name AS pihak, due_date, outstanding
FROM ap_with_outstanding
WHERE due_date <= $2::date
ORDER BY due_date, invoice_number
"""

# Giro menunggu/disetor (belum cair): informasi saja.
SQL_GIRO = """
SELECT id, cheque_number AS nomor, party_name AS pihak, cheque_type, status, cheque_date, amount
FROM cheques
WHERE tenant_id = $1 AND status IN ('pending', 'deposited') AND cheque_date <= $2::date
ORDER BY cheque_date, cheque_number
"""

_HARI = ("Sen", "Sel", "Rab", "Kam", "Jum", "Sab", "Min")


async def rinci_aktif(conn, tid: str) -> bool:
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG_RINCI)) is True


def _uang(nama: str, nilai: Decimal) -> dict:
    return {nama: str(nilai.quantize(_SEN)), f"{nama}_text": rp(nilai)}


def _dok(jenis: str, r) -> dict:
    return {"jenis": jenis, "id": str(r["id"]), "nomor": r["nomor"], "pihak": r["pihak"], "jatuh_tempo": r["due_date"].isoformat(),
            **_uang("nominal", Decimal(str(r["outstanding"])))}


def _jumlah(baris, kolom: str = "outstanding") -> Decimal:
    return sum((Decimal(str(r[kolom])) for r in baris), Decimal(0))


def susun(saldo_awal: Decimal, hari_ini: date, hari: int, piutang, utang, giro) -> dict:
    """Murni. Jendela = hari_ini .. hari_ini+hari-1 (sama dengan total proyeksi 7 hari). Lewat jatuh tempo TIDAK masuk saldo proyeksi."""
    akhir = hari_ini + timedelta(days=hari - 1)
    saldo, total_masuk, total_keluar, minus = saldo_awal, Decimal(0), Decimal(0), None
    daftar = []
    for i in range(hari):
        tgl = hari_ini + timedelta(days=i)
        m = [r for r in piutang if r["due_date"] == tgl]
        k = [r for r in utang if r["due_date"] == tgl]
        masuk, keluar = _jumlah(m), _jumlah(k)
        saldo += masuk - keluar
        total_masuk += masuk
        total_keluar += keluar
        if saldo < 0 and minus is None:
            minus = tgl
        daftar.append({"tanggal": tgl.isoformat(), "label": _HARI[tgl.weekday()], **_uang("masuk", masuk), **_uang("keluar", keluar),
                       **_uang("saldo", saldo), "dokumen": [_dok("piutang", r) for r in m] + [_dok("utang", r) for r in k]})
    telat_m = [r for r in piutang if r["due_date"] < hari_ini]
    telat_k = [r for r in utang if r["due_date"] < hari_ini]
    return {
        "hari": hari, "dari": hari_ini.isoformat(), "sampai": akhir.isoformat(),
        **_uang("saldo_awal", saldo_awal), **_uang("total_masuk", total_masuk), **_uang("total_keluar", total_keluar),
        **_uang("saldo_akhir", saldo),
        "peringatan": f"Kas mungkin tidak cukup pada {minus.isoformat()}" if minus else None,
        "rincian": daftar,
        "lewat_jatuh_tempo": {
            "keterangan": "Belum masuk hitungan saldo proyeksi.",
            **_uang("masuk", _jumlah(telat_m)), **_uang("keluar", _jumlah(telat_k)),
            "dokumen": [_dok("piutang", r) for r in telat_m] + [_dok("utang", r) for r in telat_k],
        },
        "giro_belum_cair": {
            "keterangan": "Informasi: giro belum cair tidak dijumlahkan ke saldo proyeksi.",
            "dokumen": [{"id": str(r["id"]), "nomor": r["nomor"], "pihak": r["pihak"], "jenis": r["cheque_type"], "status": r["status"],
                         "tanggal_giro": r["cheque_date"].isoformat(), **_uang("nominal", Decimal(str(r["amount"])))} for r in giro],
        },
    }


async def rinci(conn, tid: str, hari_ini: date, hari: int) -> dict:
    efektif = "AND is_effective_journal(je.id)" if await proyeksi_efektif_aktif(conn, tid) else ""
    saldo = Decimal(str(await conn.fetchval(SQL_SALDO.replace("{efektif}", efektif), tid) or 0))
    akhir = hari_ini + timedelta(days=hari - 1)
    return susun(saldo, hari_ini, hari, await conn.fetch(SQL_PIUTANG, tid, akhir), await conn.fetch(SQL_UTANG, tid, akhir),
                 await conn.fetch(SQL_GIRO, tid, akhir))
