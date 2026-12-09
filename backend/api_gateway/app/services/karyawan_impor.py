"""Impor karyawan tahap 2 (flag gelap karyawan_impor_v1). Pola impor kategori/barang: baca .xlsx -> pratinjau READ ONLY -> tulis ATOMIK
(penentu rencana() SAMA; tulis memvalidasi ulang di bawah kunci). BUAT saja (tak memperbarui yang ada). Tanpa NIK/NPWP/alamat/telepon."""
import io
import re
from datetime import date, datetime
from typing import Optional

from fastapi import HTTPException
from pydantic import ValidationError

from ..schemas.employees import CreateEmployeeRequest

FLAG = "karyawan_impor_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
MAKS_BARIS = 200
KOLOM = [("kode", "Kode"), ("nama", "Nama"), ("bagian", "Bagian"), ("jabatan", "Jabatan"), ("ptkp", "Status PTKP"), ("jenis", "Jenis"),
         ("tanggal_masuk", "Tanggal masuk"), ("bank", "Bank"), ("rekening", "Nomor rekening"), ("cara_bayar", "Cara bayar")]
JENIS = {"": "tetap", "tetap": "tetap", "tidak tetap": "tidak_tetap", "tidak_tetap": "tidak_tetap", "harian": "tidak_tetap"}
CARA = {"": None, "transfer": "transfer", "tunai": "cash", "cash": "cash"}
SQL_ADA = "SELECT employee_code, name, pay_group_id FROM employees WHERE tenant_id = $1"
SQL_GRUP = "SELECT id FROM pay_groups WHERE tenant_id = $1 AND id = $2"
SQL_TULIS = ("INSERT INTO employees (tenant_id, employee_code, name, department, position, ptkp_status, tax_method, employee_type, join_date, bank_name, "
             "bank_account_number, payment_method, jkk_risk_level, is_bpjs_kes, is_bpjs_jht, is_bpjs_jp, pay_group_id) "
             "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17) RETURNING id")


def blok(code: str, message: str, field: Optional[str] = None) -> dict:
    return {"code": code, "message": message, **({"field": field} if field else {})}


def _norm(x) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(x or "").lower()).strip()


def _teks(v) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    t = " ".join(str(v).split())
    return t[1:] if t[:1] == "'" and t[1:2] in ("=", "+", "-", "@") else t      # apostrof penetral dari berkas ekspor


def _tanggal(v):
    """-> date | None (kosong) | False (tak terbaca)."""
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    t = _teks(v)
    if not t:
        return None
    for pola in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return datetime.strptime(t, pola).date()
        except ValueError:
            pass
    return False


def templat_xlsx() -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Karyawan"
    ws.append([j for _, j in KOLOM])
    for c in ws[1]:
        c.font = Font(bold=True)
    for col in ("A", "I"):                       # kode + nomor rekening = teks (nol di depan tak hilang)
        for i in range(2, MAKS_BARIS + 2):
            ws[f"{col}{i}"].number_format = "@"
    p = wb.create_sheet("Petunjuk")
    for t in ["Satu baris = satu karyawan baru. Wajib: Nama. Karyawan yang sudah ada tidak diperbarui.",
              "Status PTKP: TK0-TK3, K0-K3, KI0-KI3 (kosong = TK0). Jenis: Tetap atau Tidak tetap (kosong = Tetap).",
              "Tanggal masuk: 2026-01-31 atau 31/01/2026. Cara bayar: Transfer atau Tunai (kosong = Transfer bila ada nomor rekening).",
              f"Maksimal {MAKS_BARIS} baris per impor. NIK, NPWP, dan gaji diisi di halaman karyawan."]:
        p.append([t])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def baca_xlsx(isi: bytes) -> dict:
    from openpyxl import load_workbook
    try:
        rows = list(load_workbook(io.BytesIO(isi), read_only=True, data_only=True).worksheets[0].iter_rows(values_only=True))
    except Exception:
        raise HTTPException(status_code=400, detail={"code": "BERKAS_TIDAK_TERBACA", "message": "Berkas bukan Excel (.xlsx) yang sah."})
    kenal = {_norm(j): k for k, j in KOLOM}
    kepala = [kenal.get(_norm(h)) for h in (rows[0] if rows else [])]
    if "nama" not in kepala:
        raise HTTPException(status_code=400, detail={"code": "KOLOM_TIDAK_DIKENAL", "message": "Kolom Nama tidak ditemukan. Pakai templat impor karyawan."})
    tak = [str(h).strip() for h, k in zip(rows[0], kepala) if h is not None and not k]
    baris = []
    for r in rows[1:]:
        b = {}
        for k, v in zip(kepala, r):
            if not k or v is None or str(v).strip() == "":
                continue
            if k == "tanggal_masuk":
                d = _tanggal(v)
                b[k] = d.isoformat() if d else _teks(v)
            else:
                b[k] = _teks(v)
        if b:
            baris.append(b)
    return {"baris": baris, "tak_dipakai": tak, "peringatan": [f"Kolom '{j}' tidak dipakai" for j in tak]}


async def rencana(conn, tid: str, baris: list, pay_group_id, cakupan) -> dict:
    """Baca saja. cakupan = None (OWNER/ADMIN) | set grup yang dapat diakses. -> {ok, blocks, ringkas, baris[{no, ok, blocks, rencana}]}."""
    gagal = lambda c, m: {"ok": False, "blocks": [blok(c, m)], "ringkas": None, "baris": []}
    if not baris:
        return gagal("TANPA_BARIS", "Tidak ada baris karyawan.")
    if len(baris) > MAKS_BARIS:
        return gagal("TERLALU_BANYAK", f"Maksimal {MAKS_BARIS} baris per impor (ada {len(baris)}).")
    if not pay_group_id or (cakupan is not None and str(pay_group_id) not in cakupan):      # sama dengan Buat karyawan: grup gaji wajib
        return gagal("GRUP_GAJI_WAJIB", "Pilih grup gaji yang Anda kelola untuk karyawan yang diimpor.")
    if not await conn.fetchrow(SQL_GRUP, tid, pay_group_id):
        return gagal("GRUP_GAJI_TIDAK_DITEMUKAN", "Grup gaji tidak ditemukan.")
    ada = await conn.fetch(SQL_ADA, tid)
    kode_ada = {_norm(r["employee_code"]) for r in ada if r["employee_code"]}
    nama_ada = {_norm(r["name"]) for r in ada if cakupan is None or str(r["pay_group_id"]) in cakupan}     # di luar cakupan tak dibocorkan
    dipakai, kode_berkas, nama_berkas, out, nomor = set(kode_ada), {}, {}, [], len(ada)
    for no, b in enumerate(baris, 1):
        bl = []
        b = b if isinstance(b, dict) else {}
        nama, kode, rek = _teks(b.get("nama")), _teks(b.get("kode")), _teks(b.get("rekening"))
        if not nama:
            bl.append(blok("NAMA_WAJIB", "Nama karyawan wajib diisi.", "nama"))
        jenis = JENIS.get(_teks(b.get("jenis")).lower())
        if jenis is None:
            bl.append(blok("JENIS_TIDAK_SAH", "Jenis harus Tetap atau Tidak tetap.", "jenis"))
        cara_teks = _teks(b.get("cara_bayar")).lower()
        if cara_teks not in CARA:
            bl.append(blok("CARA_BAYAR_TIDAK_SAH", "Cara bayar harus Transfer atau Tunai.", "cara_bayar"))
        tgl = _tanggal(b.get("tanggal_masuk"))
        if tgl is False:
            bl.append(blok("TANGGAL_TIDAK_SAH", "Tanggal masuk tidak terbaca (contoh 2026-01-31).", "tanggal_masuk"))
        ptkp = _teks(b.get("ptkp")).upper().replace("/", "").replace(" ", "") or "TK0"
        kk = _norm(kode)
        if kk:
            if kk in kode_berkas:
                bl.append(blok("KODE_GANDA_DI_BERKAS", f"Kode '{kode}' muncul juga di baris {kode_berkas[kk]}.", "kode"))
            elif kk in kode_ada:
                bl.append(blok("KODE_SUDAH_DIPAKAI", f"Kode '{kode}' sudah dipakai.", "kode"))
            kode_berkas.setdefault(kk, no)
            dipakai.add(kk)
        kn = _norm(nama)
        if kn and not kk:
            if kn in nama_ada:
                bl.append(blok("KARYAWAN_SUDAH_ADA", f"'{nama}' sudah terdaftar. Isi Kode berbeda bila memang orang lain.", "nama"))
            elif kn in nama_berkas:
                bl.append(blok("NAMA_GANDA_DI_BERKAS", f"'{nama}' muncul juga di baris {nama_berkas[kn]}.", "nama"))
            nama_berkas.setdefault(kn, no)
        data = None
        if not bl:
            try:
                data = CreateEmployeeRequest(name=nama, pay_group_id=pay_group_id, department=_teks(b.get("bagian")) or None, position=_teks(b.get("jabatan")) or None, ptkp_status=ptkp,
                                             employee_type=jenis, join_date=tgl, bank_name=_teks(b.get("bank")) or None, bank_account_number=rek or None)
            except ValidationError as e:
                medan = str(e.errors()[0]["loc"][0])
                bl.append(blok("NILAI_TIDAK_SAH", "Status PTKP tidak dikenal." if medan == "ptkp_status" else f"Nilai {medan} tidak sah.", "ptkp" if medan == "ptkp_status" else medan))
        out.append({"no": no, "ok": not bl, "blocks": bl, "rencana": {"kode": kode or None, "nama": nama, "ptkp": ptkp, "jenis": jenis, "rekening": rek or None}, "_data": data,
                    "_cara": CARA.get(cara_teks)})
    for x in out:                                   # kode otomatis sesudah semua kode berkas diketahui (tak bertabrakan)
        if x["ok"] and not x["rencana"]["kode"]:
            nomor += 1
            while _norm(f"EMP{nomor:04d}") in dipakai:
                nomor += 1
            x["rencana"]["kode"] = f"EMP{nomor:04d}"
    ok = all(x["ok"] for x in out)
    return {"ok": ok, "blocks": [], "ringkas": {"karyawan": len(out), "siap": sum(x["ok"] for x in out), "bermasalah": sum(not x["ok"] for x in out)}, "baris": out}


def bersih(r: dict) -> dict:
    return {**r, "baris": [{k: v for k, v in x.items() if not k.startswith("_")} for x in r["baris"]]}


async def tulis(conn, tid: str, baris: list, pay_group_id, cakupan, user_id, catat) -> dict:
    """Di transaksi pemanggil. Kunci tenant -> validasi ULANG -> satu baris salah = tolak semua."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"EMPLOYEE_IMPORT:{tid}")
    r = await rencana(conn, tid, baris, pay_group_id, cakupan)
    if not r["ok"]:
        s = bersih(r)
        raise HTTPException(status_code=422, detail={"code": "IMPOR_DITOLAK", "message": "Impor ditolak; tidak ada karyawan yang disimpan.", "blocks": s["blocks"],
                                                     "baris": [x for x in s["baris"] if not x["ok"]]})
    hasil = []
    for x in r["baris"]:
        d, kode = x["_data"], x["rencana"]["kode"]
        row = await conn.fetchrow(SQL_TULIS, tid, kode, d.name, d.department, d.position, d.ptkp_status, d.tax_method, d.employee_type, d.join_date, d.bank_name,
                                  d.bank_account_number, x["_cara"], d.jkk_risk_level, d.is_bpjs_kes, d.is_bpjs_jht, d.is_bpjs_jp, pay_group_id)
        await catat(conn, tid, user_id, "EMPLOYEE_IMPORTED", "employee", row["id"], {"kode": kode, "impor": True})
        hasil.append({"no": x["no"], "id": str(row["id"]), "kode": kode, "nama": d.name})
    return {"jumlah": len(hasil), "karyawan": hasil}
