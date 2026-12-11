"""Teks siap tampil Giro/Cek (audit kontrak K&B 12 Des #3): status, tipe, tanggal, jatuh tempo -- dari server, aditif (medan lama utuh).
Kata = peta FE lama (LABEL_STATUS_GIRO / LABEL_TIPE_GIRO / kalimatTempo) dipindah ke server agar FE tak menebak."""
from typing import Optional

from .teks_galat import tanggal_pendek

STATUS_TEKS = {"pending": "Belum dicairkan", "deposited": "Disetor", "cleared": "Cair", "bounced": "Ditolak bank", "cancelled": "Dibatalkan", "replaced": "Diganti"}
TIPE_TEKS = {"received": "Masuk", "issued": "Keluar"}
STATUS_AKHIR = ("cleared", "cancelled", "replaced")      # status akhir: tak perlu kalimat jatuh tempo


def status_text(status) -> str:
    return STATUS_TEKS.get(status, str(status or ""))


def tipe_text(tipe) -> str:
    return TIPE_TEKS.get(tipe, str(tipe or ""))


def tempo_text(hari: Optional[int], status) -> str:
    """days_until_due server -> 'Jatuh tempo hari ini' | 'N hari lagi' | 'Lewat N hari' | '' (tanpa tanggal / status akhir)."""
    if hari is None or status in STATUS_AKHIR:
        return ""
    if hari == 0:
        return "Jatuh tempo hari ini"
    return f"{hari} hari lagi" if hari > 0 else f"Lewat {-hari} hari"


def hari_tempo(cheque_date, hari_ini) -> Optional[int]:
    """Sisa hari ke jatuh tempo dari TANGGAL BISNIS tenant (detail). None bila tanpa tanggal."""
    return (cheque_date - hari_ini).days if cheque_date and hari_ini else None


def teks_giro(row) -> dict:
    """row = baris cheques (dict-like; days_until_due opsional) -> {status_text, tipe_text, cheque_date_text, tempo_text}."""
    tgl = row["cheque_date"]
    hari = row["days_until_due"] if "days_until_due" in row.keys() else None
    return {"status_text": status_text(row["status"]), "tipe_text": tipe_text(row["cheque_type"]),
            "cheque_date_text": tanggal_pendek(tgl) if tgl else "", "tempo_text": tempo_text(hari, row["status"])}
