"""Parser mutasi bank untuk Bank Feed (BF-1a; KONTRAK-bankfeed §3). MURNI: tanpa DB/jaringan; uang selalu Decimal.

Format: KlikBCA CSV "Download Mutasi" (latin-1; kepala `No. Rekening,=,'…`; baris `'dd/mm/yyyy,ket,'cabang,jumlah,CR|DB,saldo[,id_baris]`;
kaki Saldo Awal/Kredit/Debet/Saldo Akhir) + CSV generik (`peta_kolom` usulan/dari pengguna). PDF e-statement = BF-3 (bukan di sini).
- Pembaca csv BERKUTIP per baris: keterangan memuat koma (`"KARTU DEBIT …, ****0128"`); koma tak berkutip disambung defensif.
- Baris PEND (belum dibukukan bank) DILEWATI dan dihitung (`dilewati`), TAPI ikut kaki berkas & rantai saldo (terukur dari fixture Nov: Kredit/Debet
  bank = nyata + PEND; Saldo Akhir = saldo baris PEND terakhir). Urutan berkas penuh ada di `urut`; `baris` hanya yang nyata.
- Kontinuitas (TESTER-1): kaki berkas == Σ baris, Saldo Awal + Kredit - Debet == Saldo Akhir, saldo per baris berurutan -> blok
  BERKAS_TAK_SEIMBANG berkalimat (SATU blok: masalah pertama menurut urutan Kredit, Debet, Saldo akhir, baris).
- Sidik anti-duplikat: sha256(tenant | rekening | tanggal | arah | nominal | keterangan_normal | saldo); tanpa saldo -> kemunculan ke-n tupel yang sama."""
import csv
import hashlib
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Optional

from . import teks_galat as tg

MAKS_BARIS = 5000                       # O3 kontrak: batas baris per impor
SEN = Decimal("0.01")
_KUNCI_KAKI = {"saldo awal": "saldo_awal", "kredit": "kredit", "debet": "debet", "saldo akhir": "saldo_akhir"}


@dataclass
class BarisBank:
    baris_ke: int
    tanggal: Optional[date]
    keterangan: str
    nominal: Decimal
    arah: str                           # 'masuk' | 'keluar'
    saldo: Optional[Decimal]
    mentah: str
    pend: bool = False


@dataclass
class HasilBaca:
    format: str
    rekening_berkas: Optional[str] = None
    baris: list = field(default_factory=list)       # TANPA PEND
    urut: list = field(default_factory=list)        # SEMUA baris berkas (nyata + PEND) urutan berkas; untuk pemeriksaan kaki/saldo
    dilewati: list = field(default_factory=list)    # [{alasan, n}]
    saldo_awal: Optional[Decimal] = None
    saldo_akhir: Optional[Decimal] = None
    kredit: Optional[Decimal] = None
    debet: Optional[Decimal] = None
    peta_kolom: Optional[dict] = None
    blocks: list = field(default_factory=list)      # [{code, message}]


def _blok(hasil: HasilBaca, code: str, message: str) -> None:
    hasil.blocks.append({"code": code, "message": message})


# ---------------------------------------------------------------- nilai dasar
def normalisasi_keterangan(teks) -> str:
    """Huruf kecil, spasi tunggal, buang kode transaksi BCA yang bervariasi (`0108/FTSCY/WS95031`, nomor QR). Fungsi MURNI."""
    s = str(teks or "").lower()
    s = re.sub(r"\b\d{4}/ftscy/ws\d+\b|\bftscy/ws\d+\b|\bws\d{4,}\b", " ", s)
    s = re.sub(r"\bqr[\s:-]*\d{6,}\b", " ", s)
    return " ".join(s.split())


def parse_uang(teks, gaya: str = "auto") -> Decimal:
    """'3900000.00' / '3.900.000,00' / 'Rp 1.250.000' / '1,250.50' / '150,5' -> Decimal. gaya='us' (KlikBCA): hanya digit + titik desimal.
    Ambigu ('1.500') dibaca ribuan (Indonesia). Sampah -> ValueError (tak pernah menebak diam-diam)."""
    if teks is None:
        raise ValueError("uang kosong")
    s = re.sub(r"^rp\.?", "", str(teks).strip().replace(" ", ""), flags=re.I)
    if not s:
        raise ValueError("uang kosong")
    negatif = s.startswith("-") or (s.startswith("(") and s.endswith(")"))
    s = s.lstrip("-").strip("()")
    tanda = -1 if negatif else 1
    try:
        if gaya == "us":
            if not re.fullmatch(r"\d+(\.\d+)?", s):
                raise ValueError("format uang")
            return tanda * Decimal(s)
        if "." in s and "," in s:
            des = "." if s.rfind(".") > s.rfind(",") else ","
            rib = "," if des == "." else "."
            bagian = s.split(des)
            if len(bagian) != 2 or not re.fullmatch(r"\d{1,3}(" + re.escape(rib) + r"\d{3})*", bagian[0]) or not re.fullmatch(r"\d+", bagian[1]):
                raise ValueError("format uang")
            return tanda * Decimal(bagian[0].replace(rib, "") + "." + bagian[1])
        for pisah in (",", "."):
            if pisah in s:
                if re.fullmatch(r"\d{1,3}(" + re.escape(pisah) + r"\d{3})+", s):
                    return tanda * Decimal(s.replace(pisah, ""))
                if re.fullmatch(r"\d+" + re.escape(pisah) + r"\d{1,2}", s) or (pisah == "." and re.fullmatch(r"\d+\.\d+", s)):
                    return tanda * Decimal(s.replace(pisah, "."))
                raise ValueError("format uang")
        if not re.fullmatch(r"\d+", s):
            raise ValueError("format uang")
        return tanda * Decimal(s)
    except InvalidOperation as e:
        raise ValueError("format uang") from e


def parse_tanggal(teks) -> date:
    s = str(teks or "").strip().lstrip("'").strip()
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        a, b, c = int(m[1]), int(m[2]), int(m[3])
    else:
        m = re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{2}|\d{4})", s)
        if not m:
            raise ValueError(f"tanggal tak dikenal: {s!r}")
        c, b, a = int(m[1]), int(m[2]), int(m[3])
        a = a + 2000 if a < 100 else a
    return date(a, b, c)


# ---------------------------------------------------------------- sidik
def beri_sidik(tenant_id: str, rekening_id, baris: list) -> list:
    """Sidik tiap baris. Bersaldo -> saldo ikut; tanpa saldo -> kemunculan ke-n tupel yang sama DALAM berkas (urutan, bukan nomor baris)."""
    hitung, hasil = {}, []
    for b in baris:
        norma = normalisasi_keterangan(b.keterangan)
        nominal = format(b.nominal.quantize(SEN), "f")
        if b.saldo is not None:
            ujung = format(b.saldo.quantize(SEN), "f")
        else:
            kunci = (b.tanggal, b.arah, nominal, norma)
            hitung[kunci] = hitung.get(kunci, 0) + 1
            ujung = f"#{hitung[kunci]}"
        bahan = "\x1f".join([str(tenant_id), str(rekening_id), b.tanggal.isoformat(), b.arah, nominal, norma, ujung])
        hasil.append(hashlib.sha256(bahan.encode("utf-8")).hexdigest())
    return hasil


# ---------------------------------------------------------------- KlikBCA CSV
def _baris_csv(teks: str) -> list:
    """[(nomor baris berkas 1-based, teks baris mentah, kolom)] -- csv.reader BERKUTIP per baris."""
    keluar = []
    for i, mentah in enumerate(teks.splitlines(), 1):
        if not mentah.strip():
            continue
        try:
            kolom = next(csv.reader([mentah]))
        except (csv.Error, StopIteration):
            kolom = mentah.split(",")
        keluar.append((i, mentah, kolom))
    return keluar


def _klikbca(teks: str) -> HasilBaca:
    h = HasilBaca(format="klikbca_csv")
    kolom_kepala, rusak, pend, mata_uang = None, [], 0, None
    for nomor, mentah, kolom in _baris_csv(teks):
        awal = kolom[0].strip()
        kunci = awal.lower().rstrip(".")
        if kunci in ("no. rekening", "no rekening") and len(kolom) >= 3:
            h.rekening_berkas = kolom[2].strip().lstrip("'")
            continue
        if kunci == "mata uang" and len(kolom) >= 3:
            mata_uang = kolom[2].strip().upper()
            continue
        if kunci == "nama" and len(kolom) >= 3:
            continue
        if kunci == "tanggal" and len(kolom) >= 4 and kolom[1].strip().lower() == "keterangan":
            kolom_kepala = kolom
            continue
        if awal.lower() in _KUNCI_KAKI and len(kolom) >= 3 and kolom[1].strip() == "=":
            try:
                setattr(h, _KUNCI_KAKI[awal.lower()], parse_uang(kolom[2], "us"))
            except ValueError:
                rusak.append((nomor, f"kaki '{awal}' tak terbaca"))
            continue
        if kolom_kepala is None:
            continue
        ekstra = max(len(kolom) - len(kolom_kepala), 0)   # koma tak berkutip di keterangan -> sambung
        ket = ",".join(kolom[1:2 + ekstra]).strip()
        sisa = kolom[2 + ekstra:]
        adalah_pend = awal.lstrip("'").upper() == "PEND"
        try:
            tanggal = None if adalah_pend else parse_tanggal(awal)
            if len(sisa) < 4:
                raise ValueError("kolom kurang")
            nominal = parse_uang(sisa[1], "us")
            dbcr = sisa[2].strip().upper()
            if dbcr not in ("CR", "DB") or nominal <= 0:
                raise ValueError("DB/CR atau jumlah tak sah")
            saldo = parse_uang(sisa[3], "us") if sisa[3].strip() else None
        except ValueError as e:
            rusak.append((nomor, str(e)))
            continue
        b = BarisBank(baris_ke=nomor, tanggal=tanggal, keterangan=ket, nominal=nominal,
                      arah="masuk" if dbcr == "CR" else "keluar", saldo=saldo, mentah=mentah, pend=adalah_pend)
        h.urut.append(b)
        if adalah_pend:
            pend += 1
        else:
            h.baris.append(b)
    if pend:
        h.dilewati.append({"alasan": "PEND (belum dibukukan bank)", "n": pend})
    if mata_uang and mata_uang != "IDR":
        _blok(h, "MATA_UANG_BUKAN_IDR", f"Berkas bermata uang {mata_uang}; Bank Feed hanya menerima rupiah (IDR).")
    if rusak:
        contoh = "; ".join(f"baris {n}: {a}" for n, a in rusak[:3])
        _blok(h, "BARIS_TAK_TERBACA", f"{len(rusak)} baris tak bisa dibaca ({contoh}). Perbaiki berkas atau unduh ulang dari KlikBCA.")
    elif not h.baris:
        _blok(h, "BERKAS_KOSONG", "Berkas tidak memuat satu pun transaksi yang sudah dibukukan bank.")
    if len(h.baris) > MAKS_BARIS:
        _blok(h, "BERKAS_TERLALU_BESAR", f"Berkas memuat {len(h.baris)} baris; paling banyak {MAKS_BARIS} baris per impor. Pecah per bulan.")
    if not rusak and h.baris:
        salah = _periksa_kaki(h)
        if salah:
            _blok(h, "BERKAS_TAK_SEIMBANG", salah)
    return h


def _periksa_kaki(h: HasilBaca) -> Optional[str]:
    """Kalimat masalah PERTAMA (Kredit, Debet, Saldo akhir, urutan saldo per baris) atau None."""
    k = sum((b.nominal for b in h.urut if b.arah == "masuk"), Decimal(0))
    d = sum((b.nominal for b in h.urut if b.arah == "keluar"), Decimal(0))
    if h.kredit is not None and h.kredit != k:
        return f"Kredit di kaki berkas {tg.rp(h.kredit)} tidak sama dengan jumlah baris CR {tg.rp(k)} (selisih {tg.rp(abs(h.kredit - k))})."
    if h.debet is not None and h.debet != d:
        return f"Debet di kaki berkas {tg.rp(h.debet)} tidak sama dengan jumlah baris DB {tg.rp(d)} (selisih {tg.rp(abs(h.debet - d))})."
    if h.saldo_awal is not None and h.saldo_akhir is not None:
        hitung = h.saldo_awal + k - d
        if hitung != h.saldo_akhir:
            return (f"Saldo akhir di kaki berkas {tg.rp(h.saldo_akhir)} tidak sama dengan saldo awal + kredit - debet ({tg.rp(hitung)}); "
                    f"selisih {tg.rp(abs(h.saldo_akhir - hitung))}.")
    if h.saldo_awal is not None:
        sebelum = h.saldo_awal
        for b in h.urut:
            if b.saldo is None:
                continue
            harap = sebelum + b.nominal if b.arah == "masuk" else sebelum - b.nominal
            tgl = b.tanggal.strftime('%d/%m/%Y') if b.tanggal else 'PEND'
            if harap != b.saldo:
                return (f"Saldo berkas tidak berurutan di baris {b.baris_ke} ({tgl}): seharusnya {tg.rp(harap)} "
                        f"tetapi berkas {tg.rp(b.saldo)} (selisih {tg.rp(abs(b.saldo - harap))}).")
            sebelum = b.saldo
    return None


# ---------------------------------------------------------------- CSV generik
_SINONIM = {
    "tanggal": {"tanggal", "tgl", "date", "transaction date", "tanggal transaksi", "posting date"},
    "keterangan": {"keterangan", "uraian", "deskripsi", "description", "narrative", "remark", "remarks", "detail", "transaction details"},
    "debit": {"debit", "debet", "db", "keluar", "withdrawal", "uang keluar"},
    "kredit": {"kredit", "credit", "cr", "masuk", "deposit", "uang masuk"},
    "jumlah": {"jumlah", "amount", "nominal", "mutasi", "nilai"},
    "arah": {"type", "tipe", "dbcr", "db/cr", "jenis", "d/c", "cr/db"},
    "saldo": {"saldo", "balance", "running balance"},
}


def usulkan_peta(header: list) -> dict:
    """Usulan peta kolom (indeks) dari baris judul; kunci yang tak ditemukan tidak ada."""
    peta = {}
    for i, judul in enumerate(header):
        j = str(judul).strip().lower()
        for kunci, daftar in _SINONIM.items():
            if j in daftar and kunci not in peta:
                peta[kunci] = i
    return peta


def _peta_sah(p: dict) -> bool:
    return "tanggal" in p and "keterangan" in p and ("jumlah" in p or "debit" in p or "kredit" in p)


def _indeks(nilai, header: list) -> Optional[int]:
    if isinstance(nilai, int):
        return nilai
    j = str(nilai).strip().lower()
    return next((i for i, x in enumerate(header) if str(x).strip().lower() == j), None)


def _arah_dari(teks: str) -> str:
    t = teks.strip().upper()
    if t in ("CR", "C", "K", "KREDIT", "CREDIT", "MASUK"):
        return "masuk"
    if t in ("DB", "D", "DEBIT", "DEBET", "KELUAR"):
        return "keluar"
    raise ValueError(f"arah tak dikenal: {teks!r}")


def _generik(teks: str, peta_kolom: Optional[dict]) -> HasilBaca:
    h = HasilBaca(format="csv")
    contoh = next((b for b in teks.splitlines() if b.strip()), "")
    pemisah = max((";", ",", "\t"), key=contoh.count) if contoh else ","
    baris = [(r.line_num, k) for r in [csv.reader(teks.splitlines(), delimiter=pemisah)] for k in r if any(c.strip() for c in k)]
    if not baris:
        _blok(h, "BERKAS_KOSONG", "Berkas kosong.")
        return h
    header = baris[0][1]
    try:
        parse_tanggal(header[0] if not peta_kolom else header[_indeks(peta_kolom.get("tanggal", 0), header) or 0])
        ada_judul = False
    except (ValueError, IndexError):
        ada_judul = True
    peta = {k: _indeks(v, header) for k, v in (peta_kolom or usulkan_peta(header)).items()}
    peta = {k: v for k, v in peta.items() if v is not None}
    h.peta_kolom = peta
    if not _peta_sah(peta):
        _blok(h, "KOLOM_TAK_DIKENALI", "Kolom berkas tak dikenali. Pilih kolom Tanggal, Keterangan, dan Jumlah (atau Debit/Kredit).")
        return h
    rusak = []
    for nomor, k in baris[1:] if ada_judul else baris:
        try:
            def sel(nama):
                i = peta.get(nama)
                return k[i].strip() if i is not None and i < len(k) else ""
            tanggal = parse_tanggal(sel("tanggal"))
            if "jumlah" in peta:
                nominal = parse_uang(sel("jumlah"))
                arah = _arah_dari(sel("arah")) if "arah" in peta else ("keluar" if nominal < 0 else "masuk")
                nominal = abs(nominal)
            else:
                db = parse_uang(sel("debit")) if sel("debit") else Decimal(0)
                kr = parse_uang(sel("kredit")) if sel("kredit") else Decimal(0)
                if (db > 0) == (kr > 0):
                    raise ValueError("isi tepat salah satu: debit atau kredit")
                arah, nominal = ("keluar", db) if db > 0 else ("masuk", kr)
            if nominal <= 0:
                raise ValueError("jumlah harus lebih dari nol")
            saldo = parse_uang(sel("saldo")) if sel("saldo") else None
        except (ValueError, IndexError) as e:
            rusak.append((nomor, str(e)))
            continue
        h.baris.append(BarisBank(baris_ke=nomor, tanggal=tanggal, keterangan=sel("keterangan"), nominal=nominal, arah=arah, saldo=saldo,
                                 mentah=pemisah.join(k)))
    if rusak:
        contoh_rusak = "; ".join(f"baris {n}: {a}" for n, a in rusak[:3])
        _blok(h, "BARIS_TAK_TERBACA", f"{len(rusak)} baris tak bisa dibaca ({contoh_rusak}).")
    elif not h.baris:
        _blok(h, "BERKAS_KOSONG", "Berkas tidak memuat transaksi.")
    if len(h.baris) > MAKS_BARIS:
        _blok(h, "BERKAS_TERLALU_BESAR", f"Berkas memuat {len(h.baris)} baris; paling banyak {MAKS_BARIS} baris per impor.")
    return h


# ---------------------------------------------------------------- OFX (G13)
_OFX_BLOK = re.compile(r"<STMTTRN>(.*?)(?:</STMTTRN>|(?=<STMTTRN>)|(?=</BANKTRANLIST>)|\Z)", re.S | re.I)


def _ofx_medan(blok: str, nama: str) -> str:
    """Nilai tag OFX (SGML 1.x tanpa penutup atau XML 2.x): teks sesudah <NAMA> sampai '<' berikutnya / akhir baris."""
    m = re.search(rf"<{nama}>\s*([^<\r\n]*)", blok, re.I)
    return m.group(1).strip() if m else ""


def _ofx_tanggal(teks: str) -> date:
    d = re.match(r"^(\d{4})(\d{2})(\d{2})", teks.strip())
    if not d:
        raise ValueError(f"tanggal OFX tak dikenali: {teks!r}")
    return date(int(d.group(1)), int(d.group(2)), int(d.group(3)))


@dataclass
class TrxOfx:
    """Satu <STMTTRN> apa adanya. galat != None = transaksi tak terbaca (tanggal/jumlah). jumlah bertanda (negatif = keluar)."""
    n: int
    tanggal: Optional[date]
    jumlah: Optional[Decimal]
    nama: str
    memo: str
    tipe: str
    fitid: Optional[str]
    mentah: str
    galat: Optional[str] = None
    galat_jenis: Optional[str] = None      # 'tanggal' | 'jumlah' (kelas PARSE; dipakai impor sesi utk alasan unparseable_*)


def ofx_transaksi(teks: str) -> list:
    """SATU pembaca OFX/QFX (SGML 1.x tanpa penutup atau XML 2.x; stdlib, TANPA ofxparse). Per transaksi, galat dicatat di baris (tak melempar):
    pemanggil menentukan kebijakan (Bank Feed: blok semua; impor sesi rekonsiliasi: lewati baris, nol = benign)."""
    out = []
    for n, b in enumerate(_OFX_BLOK.findall(teks), 1):
        t = TrxOfx(n=n, tanggal=None, jumlah=None, nama=_ofx_medan(b, "NAME"), memo=_ofx_medan(b, "MEMO"), tipe=_ofx_medan(b, "TRNTYPE"),
                   fitid=_ofx_medan(b, "FITID") or None, mentah=re.sub(r"\s+", " ", b).strip())
        try:
            t.tanggal = _ofx_tanggal(_ofx_medan(b, "DTPOSTED"))
        except (ValueError, IndexError) as e:
            t.galat, t.galat_jenis = str(e), "tanggal"
        else:
            try:
                t.jumlah = parse_uang(_ofx_medan(b, "TRNAMT").lstrip("+"), "us")
            except (ValueError, IndexError) as e:
                t.galat, t.galat_jenis = str(e), "jumlah"
        out.append(t)
    return out


def _ofx(teks: str) -> HasilBaca:
    """OFX/QFX (bank mana pun yang mengekspor OFX): STMTTRN -> baris. TRNAMT bertanda (negatif = keluar); keterangan = NAME + MEMO; FITID tak dipakai (sidik
    baku tetap dari isi baris). LEDGERBAL/BALAMT -> saldo_akhir; ACCTID -> rekening_berkas. Tanpa saldo per baris (OFX tak membawanya) -> sidik pakai kemunculan ke-n."""
    h = HasilBaca(format="ofx")
    h.rekening_berkas = _ofx_medan(teks, "ACCTID") or None
    bal = re.search(r"<LEDGERBAL>.*?<BALAMT>\s*([^<\r\n]*)", teks, re.S | re.I)
    if bal:
        try:
            h.saldo_akhir = parse_uang(bal.group(1).lstrip("+"), "us")
        except ValueError:
            pass
    trx = ofx_transaksi(teks)
    if not trx:
        _blok(h, "BERKAS_KOSONG", "Berkas OFX tidak memuat transaksi.")
        return h
    rusak = []
    for t in trx:
        galat = t.galat or ("jumlah harus lebih dari nol" if t.jumlah == 0 else None)
        if galat:
            rusak.append((t.n, galat))
            continue
        ket = " ".join(x for x in (t.nama, t.memo) if x) or t.tipe
        h.baris.append(BarisBank(baris_ke=t.n, tanggal=t.tanggal, keterangan=ket, nominal=abs(t.jumlah), arah="keluar" if t.jumlah < 0 else "masuk", saldo=None,
                                 mentah=t.mentah))
    if rusak:
        _blok(h, "BARIS_TAK_TERBACA", f"{len(rusak)} transaksi OFX tak bisa dibaca ({'; '.join(f'ke-{n}: {a}' for n, a in rusak[:3])}).")
    elif len(h.baris) > MAKS_BARIS:
        _blok(h, "BERKAS_TERLALU_BESAR", f"Berkas memuat {len(h.baris)} baris; paling banyak {MAKS_BARIS} baris per impor.")
    return h


def ofx_baris_sesi(isi: bytes) -> list:
    """Aturan IMPOR SESI REKONSILIASI (dipertahankan dari jalur ofxparse lama): per transaksi, urut berkas ->
    {n, jenis: 'baris'|'nol'|'galat', tanggal, deskripsi, jumlah:Decimal (sampai sen), kredit:bool, referensi, pesan, alasan}.
      baris: deskripsi = MEMO atau NAME atau 'No description'; jumlah = abs(TRNAMT) sampai sen; kredit = TRNAMT > 0; referensi = FITID
      nol  : TRNAMT == 0 = BENIGN (bukan penanda saldo; SITUS 1209 di bank_reconciliation)
      galat: tanggal/jumlah tak terbaca -> baris dilewati, berkas lanjut (BEDA dgn Bank Feed yang memblok semua); alasan = unparseable_date|unparseable_amount
             (kelas PARSE -> semua baris rusak = 400, bukan 500: kontrak status di router)
    Tak ada <STMTTRN> sama sekali -> ValueError (router: 400 'Failed to parse OFX'). Stdlib saja; TANPA ofxparse (tak ada di image prod)."""
    trx = ofx_transaksi(_teks(isi))
    if not trx:
        raise ValueError("Berkas OFX tidak memuat transaksi.")
    out = []
    for t in trx:
        r = {"n": t.n, "tanggal": t.tanggal, "deskripsi": t.memo or t.nama or "No description", "referensi": t.fitid, "jumlah": 0, "kredit": False, "pesan": None, "alasan": None}
        if t.galat:
            r.update(jenis="galat", pesan=t.galat, alasan="unparseable_date" if t.galat_jenis == "tanggal" else "unparseable_amount")
        elif t.jumlah == 0:
            r["jenis"] = "nol"
        else:
            r.update(jenis="baris", jumlah=abs(t.jumlah), kredit=t.jumlah > 0)  # sampai sen (V523 unit rekon)
        out.append(r)
    return out


# ---------------------------------------------------------------- XLSX (5 Des 2026; flag bankfeed_xlsx_v1 di pemanggil)
XLSX_MAKS_BARIS = 20000
XLSX_MAKS_URAI = 60 * 1024 * 1024      # total ukuran setelah dibuka (bom zip)


def _sel_teks(v) -> str:
    """Sel Excel -> teks yang dibaca pembaca CSV generik tanpa menebak: tanggal ISO; angka 2 desimal ('1125.00', tak pernah terbaca ribuan)."""
    if v is None:
        return ""
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
        return f"{Decimal(str(v)).quantize(SEN):f}"
    return str(v).strip()


def _xlsx(isi: bytes, peta_kolom: Optional[dict]) -> "HasilBaca":
    def gagal(kode, pesan):
        h = HasilBaca(format="xlsx")
        _blok(h, kode, pesan)
        return h
    try:
        if sum(i.file_size for i in zipfile.ZipFile(io.BytesIO(isi)).infolist()) > XLSX_MAKS_URAI:
            return gagal("BERKAS_TERLALU_BESAR", "Isi berkas Excel terlalu besar.")
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(isi), read_only=True, data_only=True)
        keluar = io.StringIO()
        tulis = csv.writer(keluar, delimiter=";")
        for n, baris in enumerate(wb.worksheets[0].iter_rows(values_only=True)):
            if n >= XLSX_MAKS_BARIS:
                return gagal("BERKAS_TERLALU_BESAR", f"Lembar Excel lebih dari {XLSX_MAKS_BARIS} baris. Bagi per periode.")
            sel = [_sel_teks(v) for v in baris]
            if any(sel):
                tulis.writerow(sel)
        wb.close()
    except Exception:  # noqa: BLE001 -- zip rusak / bukan workbook
        return gagal("FORMAT_TAK_DIKENALI", "Berkas Excel tidak bisa dibaca. Simpan ulang sebagai .xlsx atau CSV.")
    h = _generik(keluar.getvalue(), peta_kolom)
    h.format = "xlsx"
    return h


# ---------------------------------------------------------------- pintu masuk
def _teks(isi: bytes) -> str:
    for sandi in ("utf-8-sig", "latin-1"):
        try:
            return isi.decode(sandi)
        except UnicodeDecodeError:
            continue
    return isi.decode("latin-1", errors="replace")


def adalah_klikbca(isi: bytes) -> bool:
    """Kepala KlikBCA (`No. Rekening,=,`) -- penentu SAMA dgn baca(); dipakai impor sesi supaya KlikBCA dibaca pembaca Bank Feed."""
    if isi[:4] == b"PK\x03\x04":
        return False
    awal = next((b for b in _teks(isi).splitlines() if b.strip()), "")
    return bool(re.match(r"^\s*no\.?\s*rekening\s*,\s*=\s*,", awal, re.I))


def baca(isi: bytes, nama: str, peta_kolom: Optional[dict] = None) -> HasilBaca:
    """Berkas -> HasilBaca. KlikBCA CSV dikenali dari kepala `No. Rekening,=,`; XLSX (zip) lembar pertama -> CSV generik; selain itu CSV generik."""
    if isi[:4] == b"PK\x03\x04":
        return _xlsx(isi, peta_kolom)
    teks = _teks(isi)
    awal = next((b for b in teks.splitlines() if b.strip()), "")
    if re.match(r"^\s*no\.?\s*rekening\s*,\s*=\s*,", awal, re.I):
        return _klikbca(teks)
    if re.search(r"<OFX>|^\s*OFXHEADER:", teks[:4096], re.I | re.M):
        return _ofx(teks)
    if b"\x00" in isi[:512]:
        h = HasilBaca(format="csv")
        _blok(h, "FORMAT_TAK_DIKENALI", "Berkas bukan CSV teks yang dikenali. Unduh Mutasi dari KlikBCA dalam format CSV.")
        return h
    return _generik(teks, peta_kolom)
