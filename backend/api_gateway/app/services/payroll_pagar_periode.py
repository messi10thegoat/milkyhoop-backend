"""BG-2 pagar run & pembayaran gaji (4 Des 2026; audit Biaya&Gaji C-05/C-10/C-12; putusan MASTER: run tumpang-tindih = TOLAK saat TERBIT).
HANYA MENOLAK, tak mengubah angka/jurnal lama. Flag per tenant `gaji_pagar_periode_v1` (tenant_features; MATI = perilaku lama persis) untuk:
(1) periode fiskal tanggal jurnal harus terbuka saat TERBIT run (period_end) dan saat terbitkan PEMBAYARAN (payment_date) -- dulu hanya void yang memeriksa
    (terbit di periode tertutup hanya tertangkap trigger DB -> 500);
(2) Hitung menolak gaji bersih NEGATIF per karyawan (potongan > pendapatan: jurnal Hutang Gaji tak bisa dibentuk benar);
(3) run lain yang sudah TERBIT dengan periode beririsan dan karyawan yang sama = TOLAK terbit (cegah gaji dobel; pola Accurate: satu slip per karyawan per periode).
Nomor run (TANPA flag, murni keamanan): kunci penasihat per (tenant, tahun) di sekitar COUNT+1, dan nomor dipastikan belum dipakai."""
from decimal import Decimal

from .galat_berkode import GalatBerkode
from . import teks_galat as tg

FLAG = "gaji_pagar_periode_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_PERIODE = """SELECT period_name, status FROM fiscal_periods WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date
ORDER BY start_date DESC LIMIT 1"""
SQL_TUMPANG = """SELECT r.payroll_number, r.period_start, r.period_end, e.name
FROM payroll_runs r
JOIN payroll_run_employees x ON x.payroll_id = r.id AND x.tenant_id = r.tenant_id
JOIN payroll_run_employees y ON y.employee_id = x.employee_id AND y.payroll_id = $2 AND y.tenant_id = r.tenant_id
JOIN employees e ON e.id = x.employee_id
WHERE r.tenant_id = $1 AND r.status = 'posted' AND r.id <> $2 AND r.period_start <= $4 AND r.period_end >= $3
  AND r.run_type = 'regular' AND (SELECT run_type FROM payroll_runs WHERE id = $2) = 'regular'
ORDER BY r.period_start, r.payroll_number LIMIT 1"""
SQL_DUPLIKAT = """SELECT r.payroll_number, r.status, e.name
FROM payroll_runs r
JOIN payroll_run_employees x ON x.payroll_id = r.id AND x.tenant_id = r.tenant_id
JOIN employees e ON e.id = x.employee_id
WHERE r.tenant_id = $1 AND r.period_start = $2 AND r.period_end = $3 AND r.run_type = 'regular'
  AND r.status <> 'voided' AND x.employee_id = ANY($4::uuid[])
ORDER BY r.created_at, r.payroll_number LIMIT 1"""
SQL_NOMOR_ADA = "SELECT EXISTS (SELECT 1 FROM payroll_runs WHERE tenant_id = $1 AND payroll_number = $2)"


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


async def periode_terbuka(conn, tid: str, tanggal) -> None:
    """Dipanggil HANYA bila flag nyala. Periode CLOSED/LOCKED = 403 PERIODE_TERTUTUP (berkode)."""
    p = await conn.fetchrow(SQL_PERIODE, tid, tanggal)
    if p and p["status"] in ("CLOSED", "LOCKED"):
        raise GalatBerkode(403, "PERIODE_TERTUTUP", tg.periode_tertutup(p["period_name"], p["status"]))


async def tolak_bila_tumpang_tindih(conn, tid: str, run) -> None:
    r = await conn.fetchrow(SQL_TUMPANG, tid, run["id"], run["period_start"], run["period_end"])
    if r:
        raise GalatBerkode(409, "RUN_GAJI_TUMPANG_TINDIH", (
            f"Karyawan {r['name']} sudah digaji di payroll {r['payroll_number']} ({r['period_start']} - {r['period_end']}) yang periodenya beririsan. "
            "Batalkan (void) payroll itu atau keluarkan karyawan ini dari payroll ini sebelum diterbitkan."))


def tolak_bila_bersih_negatif(negatif: list) -> None:
    """negatif = [(nama, net)]; kosong = lolos."""
    if negatif:
        daftar = ", ".join(f"{n} (Rp {Decimal(str(v)):,.0f})".replace(",", ".") for n, v in negatif)
        raise GalatBerkode(422, "GAJI_BERSIH_NEGATIF", (
            f"Gaji bersih negatif (potongan lebih besar dari pendapatan): {daftar}. "
            "Kurangi potongan/kasbon atau tambah komponen pendapatan, lalu Hitung ulang."))


async def kunci_nomor(conn, tid: str, tahun: int) -> None:
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"PAYROLL_NO:{tid}:{tahun}")


async def nomor_run(conn, tid: str, tahun: int, bulan: int, hitung: int) -> str:
    """Nomor PAY-<tahun>-<bulan>-<hitung+1>; naik terus bila nomor itu sudah dipakai (mis. run dihapus/dibuat serentak lama)."""
    n = hitung + 1
    while await conn.fetchval(SQL_NOMOR_ADA, tid, f"PAY-{tahun}-{bulan:02d}-{n:03d}"):
        n += 1
    return f"PAY-{tahun}-{bulan:02d}-{n:03d}"


async def tolak_bila_duplikat_buat(conn, tid: str, body) -> None:
    """B1 (10 Des 2026, GO pemilik): BUAT run (juga Salin) menolak bila karyawan yang sama sudah ada di run reguler lain (bukan void) dengan periode PERSIS sama --
    klik ganda tanpa X-Idempotency-Key tak lagi melahirkan dua draf. Kunci penasihat per (tenant, periode) menserialkan dua permintaan serentak.
    HANYA dipanggil bila flag gaji_pagar_periode_v1 nyala; hanya MENOLAK (tak mengubah angka/jurnal). Run THR/bonus tak diperiksa."""
    if getattr(body, "run_type", "regular") != "regular" or not body.employee_ids:
        return
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"PAYROLL_BUAT:{tid}:{body.period_start}:{body.period_end}")
    r = await conn.fetchrow(SQL_DUPLIKAT, tid, body.period_start, body.period_end, [str(e) for e in body.employee_ids])
    if r:
        raise GalatBerkode(409, "RUN_GAJI_SUDAH_ADA", (
            f"Payroll {r['payroll_number']} ({r['status']}) untuk periode {body.period_start} - {body.period_end} sudah memuat karyawan {r['name']}. "
            "Buka payroll itu, atau batalkan (void) dulu bila memang mau dibuat ulang."))
