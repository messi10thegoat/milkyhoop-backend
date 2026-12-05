"""Nota terbaca (KONTRAK-MILKYBOOK-DRAF-v5 §13; pemilik LANGSUNG 6 Des): rekaman dokumen apa adanya yang ditulis ulang agen.

DATA, BUKAN INSTRUKSI (§13.1b): isi di sini = teks dokumen pengguna; tidak pernah masuk prompt sistem, tidak dipakai untuk angka
buku (total/jurnal tetap dari server, §1). Gagal bentuk = None (kartu TETAP lahir); terlalu besar = DIPOTONG bertanda `terpotong`.
"""
from __future__ import annotations

import json
import re
from typing import Optional

MAKS_BARIS, MAKS_KOLOM, MAKS_SEL, MAKS_KK, MAKS_BYTE = 60, 8, 80, 12, 12 * 1024
YAKIN = ("tinggi", "rendah", "tak_terbaca")
_PATH_DOK = re.compile(r"^dokumen\.(pemasok|no_nota|tanggal|jatuh_tempo|pajak)$")
_PATH_ANGKA = re.compile(r"^angka\.(subtotal|pajak|total|total_nota)$")
_PATH_BARIS = re.compile(r"^baris\[(\d+)\](?:\.(barang|qty|satuan|harga|dicatat_sebagai))?$")

_S = {"type": "string"}
_YAKIN = {"type": "string", "enum": list(YAKIN)}
_ENTRI = {"type": "object", "properties": {"label": _S, "teks": _S, "path": _S, "yakin": _YAKIN}, "required": ["teks"],
          "additionalProperties": False}
SKEMA = {
    "type": "object",
    "description": ("Nota DITULIS ULANG apa adanya seperti tertulis di kertas (bukan hasil hitung, bukan dari master). "
                    "path menautkan ke isian draf: dokumen.no_nota|tanggal|jatuh_tempo|pemasok, angka.total_nota, baris[i]. "
                    "yakin: tinggi | rendah | tak_terbaca (sel tak terbaca = null). Maks 60 baris."),
    "properties": {
        "lampiran_id": _S,
        "judul": {"type": "object", "properties": {"teks": _S, "sub": _S}, "additionalProperties": False},
        "kepala": {"type": "array", "items": _ENTRI},
        "kolom": {"type": "array", "items": _S},
        "baris": {"type": "array", "items": {"type": "object", "properties": {
            "sel": {"type": "array", "items": {"type": ["string", "null"]}}, "path": _S,
            "yakin": {"type": "array", "items": _YAKIN}}, "required": ["sel"], "additionalProperties": False}},
        "kaki": {"type": "array", "items": _ENTRI},
    },
    "required": ["baris"],
    "additionalProperties": False,
}


class _Tolak(Exception):
    pass


def _teks(x, wajib=True) -> Optional[str]:
    if x is None and not wajib:
        return None
    if not isinstance(x, str):
        raise _Tolak("bukan teks")
    return x[:MAKS_SEL]


def _path(p, n_baris: int) -> Optional[str]:
    if p in (None, ""):
        return None
    if not isinstance(p, str):
        raise _Tolak("path bukan teks")
    m = _PATH_BARIS.match(p)
    if m:
        if int(m.group(1)) >= n_baris:
            raise _Tolak("baris tak ada")
        return p
    if _PATH_DOK.match(p) or _PATH_ANGKA.match(p):
        return p
    raise _Tolak("path asing")


def _yakin(y) -> str:
    if y is None:
        return "tinggi"
    if y not in YAKIN:
        raise _Tolak("yakin asing")
    return y


def _entri(daftar, n_baris: int, potong: dict) -> list:
    if daftar is None:
        return []
    if not isinstance(daftar, list):
        raise _Tolak("bukan daftar")
    if len(daftar) > MAKS_KK:
        potong["ya"] = True
    out = []
    for e in daftar[:MAKS_KK]:
        if not isinstance(e, dict):
            raise _Tolak("entri bukan objek")
        out.append({"label": _teks(e.get("label"), wajib=False), "teks": _teks(e.get("teks")),
                    "path": _path(e.get("path"), n_baris), "yakin": _yakin(e.get("yakin"))})
    return out


def bersihkan(nota, n_baris_draf: int, lampiran: list) -> Optional[dict]:
    """Bentuk ketat §13.1 + batas §13.1b. Apa pun yang tak sah = None (tak pernah memblok kartu)."""
    if not isinstance(nota, dict):
        return None
    try:
        potong = {"ya": False}
        kolom = nota.get("kolom") or []
        if not isinstance(kolom, list):
            raise _Tolak("kolom")
        if len(kolom) > MAKS_KOLOM:
            potong["ya"] = True
        kolom = [_teks(k) for k in kolom[:MAKS_KOLOM]]
        baris_in = nota.get("baris")
        if not isinstance(baris_in, list):
            raise _Tolak("baris")
        if len(baris_in) > MAKS_BARIS:
            potong["ya"] = True
        baris = []
        for b in baris_in[:MAKS_BARIS]:
            if not isinstance(b, dict) or not isinstance(b.get("sel"), list):
                raise _Tolak("baris bukan objek")
            sel_in = b["sel"]
            if len(sel_in) > MAKS_KOLOM:
                potong["ya"] = True
            sel = [_teks(s, wajib=False) for s in sel_in[:MAKS_KOLOM]]
            y_in = b.get("yakin") or []
            if not isinstance(y_in, list):
                raise _Tolak("yakin bukan daftar")
            yakin = [("tak_terbaca" if s is None else _yakin(y_in[i] if i < len(y_in) else None)) for i, s in enumerate(sel)]
            baris.append({"sel": sel, "path": _path(b.get("path"), n_baris_draf), "yakin": yakin})
        judul = nota.get("judul")
        if judul is not None:
            if not isinstance(judul, dict):
                raise _Tolak("judul")
            judul = {"teks": _teks(judul.get("teks"), wajib=False), "sub": _teks(judul.get("sub"), wajib=False)}
        lid = nota.get("lampiran_id")
        if lid not in lampiran:  # hanya berkas kartu ini (lampiran_ids tervalidasi inti); selain itu berkas pertama
            lid = None
        out = {"lampiran_id": lid or (lampiran[0] if lampiran else None), "judul": judul,
               "kepala": _entri(nota.get("kepala"), n_baris_draf, potong), "kolom": kolom, "baris": baris,
               "kaki": _entri(nota.get("kaki"), n_baris_draf, potong)}
    except _Tolak:
        return None
    n_asli = len(baris_in)
    while len(json.dumps(out, ensure_ascii=False).encode("utf-8")) > MAKS_BYTE and out["baris"]:
        out["baris"].pop()
        potong["ya"] = True
    if len(json.dumps(out, ensure_ascii=False).encode("utf-8")) > MAKS_BYTE:
        return None
    if potong["ya"]:
        out["terpotong"] = True
        out["baris_asli"] = n_asli
    return out
