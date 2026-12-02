"""G14 (Kas&Bank paritas): ATURAN BANK -- aturan kategorisasi mutasi bank (Accurate "aturan bank" / QBO "bank rules"). Tabel aturan_bank sudah ada (V494; tanpa migrasi).
Aturan hanya MENGUSULKAN (jenis catat + akun lawan); TIDAK pernah memposting sendiri -- pengguna tetap menekan Catat (aturan uang tak berubah).
Penentu MURNI (`cocok`, `pilih_aturan`, `periksa`) tanpa DB; CRUD tenant eksplisit. Flag gelap aturan_bank_v1.
syarat = [{medan: keterangan|nominal, op: mengandung|sama_dengan|diawali|diakhiri|lebih_dari|kurang_dari|antara, nilai: str|num|[a,b]}] ; logika semua|salah_satu ;
tindakan = {jenis: uang_masuk|uang_keluar|pribadi, akun_id: uuid|None, catatan: str|None}. Aturan dievaluasi menurut prioritas (kecil dulu); yang pertama cocok menang."""
import json
from decimal import Decimal, InvalidOperation
from typing import Optional

from . import bankfeed_parser as BP

FLAG = "aturan_bank_v1"
MEDAN = ("keterangan", "nominal")
OP_TEKS = ("mengandung", "sama_dengan", "diawali", "diakhiri")
OP_ANGKA = ("sama_dengan", "lebih_dari", "kurang_dari", "antara")
JENIS_TINDAKAN = ("uang_masuk", "uang_keluar", "pribadi")
MAKS_SYARAT = 10
MAKS_ATURAN = 200


class AturanTakSah(ValueError):
    pass


def _angka(x) -> Decimal:
    try:
        return Decimal(str(x))
    except (InvalidOperation, ValueError):
        raise AturanTakSah("Nilai nominal harus angka.")


def periksa(syarat, logika, tindakan, arah) -> tuple:
    """-> (syarat, logika, tindakan, arah) tervalidasi/dinormalkan; AturanTakSah berkalimat bila salah."""
    if not isinstance(syarat, list) or not 1 <= len(syarat) <= MAKS_SYARAT:
        raise AturanTakSah(f"Aturan perlu 1–{MAKS_SYARAT} syarat.")
    bersih = []
    for s in syarat:
        medan, op, nilai = (s or {}).get("medan"), (s or {}).get("op"), (s or {}).get("nilai")
        if medan not in MEDAN:
            raise AturanTakSah("Syarat hanya boleh untuk keterangan atau nominal.")
        if medan == "keterangan":
            if op not in OP_TEKS or not isinstance(nilai, str) or not nilai.strip():
                raise AturanTakSah("Syarat keterangan: pilih mengandung/sama dengan/diawali/diakhiri dan isi teksnya.")
            bersih.append({"medan": medan, "op": op, "nilai": nilai.strip()})
        else:
            if op not in OP_ANGKA:
                raise AturanTakSah("Syarat nominal: pilih sama dengan/lebih dari/kurang dari/antara.")
            if op == "antara":
                if not isinstance(nilai, (list, tuple)) or len(nilai) != 2 or _angka(nilai[0]) > _angka(nilai[1]):
                    raise AturanTakSah("Nominal 'antara' perlu dua angka, batas bawah ≤ batas atas.")
                bersih.append({"medan": medan, "op": op, "nilai": [str(_angka(nilai[0])), str(_angka(nilai[1]))]})
            else:
                n = _angka(nilai)
                if n < 0:
                    raise AturanTakSah("Nominal tak boleh negatif.")
                bersih.append({"medan": medan, "op": op, "nilai": str(n)})
    if logika not in ("semua", "salah_satu"):
        raise AturanTakSah("Logika harus 'semua' atau 'salah_satu'.")
    if arah not in (None, "masuk", "keluar"):
        raise AturanTakSah("Arah harus masuk, keluar, atau kosong (keduanya).")
    t = tindakan or {}
    if t.get("jenis") not in JENIS_TINDAKAN:
        raise AturanTakSah("Tindakan: jenis catat harus uang_masuk, uang_keluar, atau pribadi.")
    if arah == "masuk" and t["jenis"] == "uang_keluar" or arah == "keluar" and t["jenis"] == "uang_masuk":
        raise AturanTakSah("Jenis tindakan tak sesuai arah aturan.")
    return bersih, logika, {"jenis": t["jenis"], "akun_id": str(t["akun_id"]) if t.get("akun_id") else None,
                            "catatan": (t.get("catatan") or "").strip()[:500] or None}, arah


def _satu(s, ket_norm: str, nominal: Decimal) -> bool:
    if s["medan"] == "keterangan":
        n = BP.normalisasi_keterangan(s["nilai"])
        return {"mengandung": n in ket_norm, "sama_dengan": ket_norm == n, "diawali": ket_norm.startswith(n), "diakhiri": ket_norm.endswith(n)}[s["op"]]
    if s["op"] == "antara":
        return Decimal(s["nilai"][0]) <= nominal <= Decimal(s["nilai"][1])
    v = Decimal(s["nilai"])
    return {"sama_dengan": nominal == v, "lebih_dari": nominal > v, "kurang_dari": nominal < v}[s["op"]]


def cocok(aturan: dict, keterangan, nominal, arah: str) -> bool:
    """Satu aturan cocok untuk baris (keterangan, nominal > 0, arah masuk|keluar)? Nominal = harga mutlak baris."""
    if not aturan.get("aktif", True) or (aturan.get("arah") and aturan["arah"] != arah):
        return False
    ket = BP.normalisasi_keterangan(keterangan)
    hasil = [_satu(s, ket, abs(Decimal(str(nominal)))) for s in aturan["syarat"]]
    return all(hasil) if aturan.get("logika", "semua") == "semua" else any(hasil)


def pilih_aturan(aturans: list, keterangan, nominal, arah: str) -> Optional[dict]:
    """Prioritas kecil dulu, lalu dibuat lebih dulu; yang pertama cocok menang."""
    for a in sorted(aturans, key=lambda x: (x.get("prioritas", 100), str(x.get("dibuat_pada") or ""), str(x.get("id")))):
        if cocok(a, keterangan, nominal, arah):
            return a
    return None


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG)) is True


def _baris(r) -> dict:
    j = lambda v: json.loads(v) if isinstance(v, str) else v
    return {"id": str(r["id"]), "bank_account_id": str(r["bank_account_id"]) if r["bank_account_id"] else None, "nama": r["nama"], "arah": r["arah"],
            "syarat": j(r["syarat"]), "logika": r["logika"], "tindakan": j(r["tindakan"]), "prioritas": r["prioritas"], "aktif": r["aktif"],
            "dibuat_pada": r["dibuat_pada"]}


_KOLOM = "id, bank_account_id, nama, arah, syarat, logika, tindakan, prioritas, aktif, dibuat_pada"


async def daftar(conn, tid: str, rekening_id) -> list:
    """Aturan yang berlaku untuk rekening itu: milik rekening + aturan semua rekening (bank_account_id NULL)."""
    return [_baris(r) for r in await conn.fetch(
        f"SELECT {_KOLOM} FROM aturan_bank WHERE tenant_id = $1 AND (bank_account_id = $2 OR bank_account_id IS NULL) ORDER BY prioritas, dibuat_pada, id", tid, rekening_id)]


async def buat(conn, tid: str, user_id, rekening_id, nama: str, arah, syarat, logika, tindakan, prioritas: int) -> dict:
    s, l, t, a = periksa(syarat, logika, tindakan, arah)
    if await conn.fetchval("SELECT COUNT(*) FROM aturan_bank WHERE tenant_id = $1", tid) >= MAKS_ATURAN:
        raise AturanTakSah(f"Maksimal {MAKS_ATURAN} aturan bank.")
    r = await conn.fetchrow(f"""INSERT INTO aturan_bank (tenant_id, bank_account_id, nama, arah, syarat, logika, tindakan, prioritas, dibuat_oleh)
                                VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7::jsonb, $8, $9) RETURNING {_KOLOM}""",
                            tid, rekening_id, nama.strip(), a, json.dumps(s), l, json.dumps(t), prioritas, user_id)
    return _baris(r)


async def ubah(conn, tid: str, aturan_id, rekening_id, nama, arah, syarat, logika, tindakan, prioritas, aktif_baru) -> Optional[dict]:
    lama = await conn.fetchrow(f"SELECT {_KOLOM} FROM aturan_bank WHERE id = $1 AND tenant_id = $2 AND (bank_account_id = $3 OR bank_account_id IS NULL)", aturan_id, tid, rekening_id)
    if not lama:
        return None
    b = _baris(lama)
    s, l, t, a = periksa(syarat if syarat is not None else b["syarat"], logika or b["logika"], tindakan if tindakan is not None else b["tindakan"], arah if arah != "-" else b["arah"])
    r = await conn.fetchrow(f"""UPDATE aturan_bank SET nama = $3, arah = $4, syarat = $5::jsonb, logika = $6, tindakan = $7::jsonb, prioritas = $8, aktif = $9, diubah_pada = now()
                                WHERE id = $1 AND tenant_id = $2 RETURNING {_KOLOM}""",
                            aturan_id, tid, (nama or b["nama"]).strip(), a, json.dumps(s), l, json.dumps(t), prioritas if prioritas is not None else b["prioritas"],
                            b["aktif"] if aktif_baru is None else aktif_baru)
    return _baris(r)


async def hapus(conn, tid: str, aturan_id, rekening_id) -> bool:
    return (await conn.fetchval("DELETE FROM aturan_bank WHERE id = $1 AND tenant_id = $2 AND (bank_account_id = $3 OR bank_account_id IS NULL) RETURNING 1", aturan_id, tid, rekening_id)) == 1


_OP_TEKS = {"mengandung": "mengandung", "sama_dengan": "sama dengan", "diawali": "diawali", "diakhiri": "diakhiri", "lebih_dari": "lebih dari", "kurang_dari": "kurang dari", "antara": "antara"}
_JENIS_TEKS = {"uang_masuk": "Uang masuk", "uang_keluar": "Uang keluar", "pribadi": "Pribadi"}


def ringkas_text(a: dict) -> str:
    """Kalimat ringkas untuk daftar (FE menampilkan apa adanya): 'Jika keterangan mengandung "ADM" → Uang keluar'."""
    from . import teks_galat as tg
    bagian = []
    for s in a["syarat"]:
        n = " dan ".join(tg.angka_laporan(Decimal(x), 2) for x in s["nilai"]) if s["op"] == "antara" else (tg.angka_laporan(Decimal(s["nilai"]), 2) if s["medan"] == "nominal" else f'"{s["nilai"]}"')
        bagian.append(f'{s["medan"]} {_OP_TEKS[s["op"]]} {n}')
    return f'Jika {(" dan " if a["logika"] == "semua" else " atau ").join(bagian)} → {_JENIS_TEKS[a["tindakan"]["jenis"]]}'
