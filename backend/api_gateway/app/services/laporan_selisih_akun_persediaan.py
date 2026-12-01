"""Laporan BACA SAJA "Selisih saldo akun persediaan vs nilai barang" (ikut Accurate; ANTREAN BE3 sesudah PARITAS-4b) -- GET /api/reports/inventory-account-variance.

Per AKUN PERSEDIAAN: nilai barang = Σ(qty × HPP) barang yang akunnya akun itu (penentu SAMA dgn posting: products.inventory_account_id, kosong ->
akun peran INVENTORY_MERCHANDISE; inventory_helpers.resolve_cogs_inventory_accounts), qty/HPP per tanggal = kueri SAMA dgn Nilai Persediaan
(laporan_nilai_persediaan: SQL_QTY_SEMUA + SQL_WAC); saldo akun = Σ(debit − kredit) jurnal efektif akun itu s.d. tanggal (Law 1/16, SQL_GL).
Toleransi per akun = Σ(|qty| × 0,005) + 0,01 (batas pembulatan WAC 2dp, sama dgn rekonsiliasi Nilai Persediaan). Selisih DILAPORKAN, tak pernah diubah.
Barang yang akunnya diganti sesudah ada jurnal akan tampil sebagai selisih di dua akun (memang itu yang perlu terlihat). Nol tulis."""
from datetime import date
from decimal import Decimal
from typing import Optional

from . import teks_galat as tg
from .laporan_nilai_persediaan import SQL_GL, SQL_QTY_SEMUA, SQL_WAC, SEN, _d, _r2

SQL_AKUN_BARANG = "SELECT id, inventory_account_id FROM products WHERE tenant_id = $1 AND id = ANY($2::uuid[])"
SQL_COA = "SELECT id, account_code, name FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])"


def susun(per_akun: dict, gl: dict, coa: dict, presisi: int) -> dict:
    """Murni. per_akun = {akun_id|None: [(qty, hpp)]} (None = barang tanpa akun & peran tak dipetakan); gl = {akun_id: Decimal}; coa = {akun_id: (kode, nama)}."""
    baris = []
    for akun in sorted(set(per_akun) | set(gl), key=lambda a: (a is None, (coa.get(a) or ("~", ""))[0])):
        isi = per_akun.get(akun, [])
        nilai = _r2(sum((_d(q) * _d(h) for q, h in isi), Decimal(0)))
        tol = _r2(sum((abs(_d(q)) * Decimal("0.005") for q, _ in isi), Decimal(0)) + SEN)
        saldo = None if akun is None else _r2(gl.get(akun, Decimal(0)))
        sel = None if saldo is None else _r2(nilai - saldo)
        if akun is None:
            status, status_text = "tak_terpetakan", "Barang tanpa akun persediaan (peran belum dipetakan)"
        elif abs(sel) <= tol:
            status, status_text = "cocok", "Cocok"
        else:
            status, status_text = "selisih", f"Selisih {tg.rp(sel)}"
        kode, nama = coa.get(akun) or (None, None)
        baris.append({"akun": None if akun is None else {"id": akun, "kode": kode, "nama": nama, "text": f"{kode} {nama}".strip()},
                      "jumlah_barang": sum(1 for q, _ in isi if _d(q) != 0),
                      "nilai_barang": float(nilai), "nilai_barang_text": tg.angka_laporan(nilai, presisi),
                      "saldo_akun": None if saldo is None else float(saldo), "saldo_akun_text": None if saldo is None else tg.angka_laporan(saldo, presisi),
                      "selisih": None if sel is None else float(sel), "selisih_text": None if sel is None else tg.angka_laporan(sel, presisi),
                      "toleransi": float(tol), "status": status, "status_text": status_text})
    t_nilai = _r2(sum((_d(b["nilai_barang"]) for b in baris), Decimal(0)))
    t_saldo = _r2(sum((_d(b["saldo_akun"]) for b in baris if b["saldo_akun"] is not None), Decimal(0)))
    n_sel = sum(1 for b in baris if b["status"] != "cocok")
    return {"baris": baris, "jumlah_akun": len(baris), "jumlah_selisih": n_sel,
            "total_nilai_barang": float(t_nilai), "total_nilai_barang_text": tg.angka_laporan(t_nilai, presisi),
            "total_saldo_akun": float(t_saldo), "total_saldo_akun_text": tg.angka_laporan(t_saldo, presisi),
            "total_selisih": float(_r2(t_nilai - t_saldo)), "total_selisih_text": tg.angka_laporan(_r2(t_nilai - t_saldo), presisi),
            "ringkasan_text": "Semua akun persediaan cocok dengan nilai barang" if n_sel == 0 else f"{n_sel} akun persediaan berselisih dengan nilai barang",
            "satuan_text": "(Disajikan dalam Rupiah)"}


async def muat(conn, tid: str, per_tanggal: date, presisi: int, akun_peran: Optional[str]) -> dict:
    wac = {str(r["product_id"]): _d(r["average_cost"]) for r in await conn.fetch(SQL_WAC, tid, per_tanggal)}
    qty = await conn.fetch(SQL_QTY_SEMUA, tid, per_tanggal)
    akun_brg = {str(r["id"]): (str(r["inventory_account_id"]) if r["inventory_account_id"] else None)
                for r in await conn.fetch(SQL_AKUN_BARANG, tid, sorted({str(r["product_id"]) for r in qty}))} if qty else {}
    per_akun: dict = {}
    for r in qty:
        pid = str(r["product_id"])
        akun = akun_brg.get(pid) or akun_peran
        per_akun.setdefault(akun, []).append((r["qty"], wac.get(pid, Decimal(0))))
    akun_semua = sorted({a for a in per_akun if a} | ({akun_peran} if akun_peran else set()))
    gl = {a: _d(await conn.fetchval(SQL_GL, tid, a, per_tanggal)) for a in akun_semua}
    coa = {str(r["id"]): (r["account_code"], r["name"]) for r in await conn.fetch(SQL_COA, tid, akun_semua)} if akun_semua else {}
    return {"per_tanggal": per_tanggal.isoformat(), **susun(per_akun, gl, coa, presisi)}
