"""KB-2 (BE5): Laporan Giro Mundur (Belum Jatuh Tempo) — flag laporan_kasbank_v1, GET saja, tanpa migrasi.

Sumber = dokumen giro (`cheques`) berstatus MENUNGGU yang tanggal jatuh temponya SESUDAH tanggal laporan (pola Accurate
"Giro Mundur"). Giro belum dijurnal ke kas/bank sebelum cair (lihat giro_laporan), jadi laporan ini dokumen-derived, bukan saldo.
Kontrol: mundur + sudah jatuh tempo (<= tanggal) == semua giro menunggu (agregat independen), tak ada baris hilang/ganda.
"""
from datetime import date
from decimal import Decimal

from .giro_laporan import JENIS_TEXT, hari_text
from .laporan_kasbank import MAKS_BARIS, U

KOLOM = "id, cheque_number, cheque_date, bank_name, cheque_type, amount, party_name, reference_number"
SQL_MUNDUR = (f"SELECT {KOLOM} FROM cheques WHERE tenant_id = $1 AND status = 'pending' AND cheque_date > $2::date "
              "AND ($3::text IS NULL OR cheque_type = $3) ORDER BY cheque_date, cheque_number LIMIT $4")
# kontrol INDEPENDEN: agregat langsung semua giro menunggu, dipecah mundur / sudah jatuh tempo
SQL_KONTROL = """SELECT COUNT(*) FILTER (WHERE cheque_date > $2::date) AS n_mundur, COALESCE(SUM(amount) FILTER (WHERE cheque_date > $2::date), 0) AS t_mundur,
       COUNT(*) FILTER (WHERE cheque_date <= $2::date) AS n_jt, COALESCE(SUM(amount) FILTER (WHERE cheque_date <= $2::date), 0) AS t_jt,
       COUNT(*) AS n_semua, COALESCE(SUM(amount), 0) AS t_semua
FROM cheques WHERE tenant_id = $1 AND status = 'pending' AND ($3::text IS NULL OR cheque_type = $3)"""

JENIS = ("received", "issued")


def _baris(r, tgl: date) -> dict:
    sisa = (r["cheque_date"] - tgl).days
    return {"id": str(r["id"]), "nomor_giro": r["cheque_number"], "jatuh_tempo": str(r["cheque_date"]), "bank": r["bank_name"],
            "jenis": r["cheque_type"], "jenis_text": JENIS_TEXT.get(r["cheque_type"], r["cheque_type"]), "pihak": r["party_name"],
            "referensi": r["reference_number"], "jumlah": U(r["amount"]), "sisa_hari": sisa, "jatuh_tempo_text": hari_text(sisa)}


def laporan(rows: list, per_tanggal: date, jenis, terpotong: bool, kontrol) -> dict:
    s = lambda rs: sum((Decimal(str(r["amount"])) for r in rs), Decimal(0))
    sub = [{"jenis": j, "jenis_text": JENIS_TEXT[j], "jumlah_baris": len([r for r in rows if r["cheque_type"] == j]),
            "total": U(s([r for r in rows if r["cheque_type"] == j]))} for j in JENIS if jenis in (None, j)]
    t_mundur, t_jt, t_semua = (Decimal(str(kontrol[k])) for k in ("t_mundur", "t_jt", "t_semua"))
    selisih = abs(t_mundur + t_jt - t_semua) + abs(int(kontrol["n_mundur"]) + int(kontrol["n_jt"]) - int(kontrol["n_semua"]))
    if not terpotong:
        selisih += abs(s(rows) - t_mundur) + abs(len(rows) - int(kontrol["n_mundur"]))
    return {"per_tanggal": str(per_tanggal), "jenis": jenis, "baris": [_baris(r, per_tanggal) for r in rows], "jumlah_baris": len(rows),
            "subtotal": sub, "total": U(s(rows)),
            "kontrol": {"menunggu_jumlah": int(kontrol["n_semua"]), "menunggu_total": U(t_semua), "sudah_jatuh_tempo_jumlah": int(kontrol["n_jt"]),
                        "sudah_jatuh_tempo_total": U(t_jt), "selisih": U(selisih), "dihitung": not terpotong},
            "terpotong": terpotong, "maks_baris": MAKS_BARIS, "satuan_text": "Rupiah"}
