"""G1: ekspor Buku Kas / Statement rekening (xlsx|csv). BACA saja: angka = hasil GET /bank-accounts/{id}/statement yang SAMA (jurnal efektif), hanya diformat teks.
Pembangun berkas dipakai bersama dgn ekspor laporan persediaan."""
from . import teks_galat as tg
from .ekspor_laporan_persediaan import A, bangun_csv, bangun_xlsx  # noqa: F401  (dipakai router)

MAKS_BARIS = 20000


def tabel_statement(d: dict, presisi: int) -> tuple:
    u = lambda x: tg.angka_laporan(x, presisi)
    kolom = ["Tanggal", "Jenis", "Keterangan", "Masuk", "Keluar", "Saldo"]
    baris = []
    for t in d["transactions"]:
        a = t["amount"]
        baris.append([t["date"], t["type"], t["description"], A(u(a), a) if a > 0 else None, A(u(abs(a)), abs(a)) if a < 0 else None,
                      A(u(t["running_balance"]), t["running_balance"])])
    bawah = [[], ["Rekening", d["account_name"]], ["Periode", f"{d['start_date']} s.d. {d['end_date']}"], ["Saldo awal", u(d["opening_balance"])],
             ["Total masuk", u(d["total_deposits"])], ["Total keluar", u(d["total_withdrawals"])], ["Saldo akhir", u(d["closing_balance"])]]
    return kolom, baris, bawah


def respons_ekspor(format: str, nama: str, nama_berkas: str, kolom, baris, bawah):
    """SATU pembangun respons ekspor laporan (csv|xlsx; X-Ekspor-Jumlah; 422 TERLALU_BANYAK). Dipakai laporan Kas&Bank dan laporan kasbon."""
    from fastapi import HTTPException
    from fastapi.responses import Response
    if len(baris) > MAKS_BARIS:
        raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {MAKS_BARIS} baris per ekspor; persempit periode."})
    if format == "csv":
        isi, mt = bangun_csv(kolom, baris, bawah), "text/csv; charset=utf-8"
    else:
        isi, mt = bangun_xlsx(nama, kolom, baris, bawah), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=isi, media_type=mt, headers={"Content-Disposition": f"attachment; filename={nama_berkas}.{format}", "X-Ekspor-Jumlah": str(len(baris))})
