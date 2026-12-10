"""Ember laju auth (B4, GO MASTER 11 Des 2026; flag gelap AUTH_LAJU_V1, MATI = perilaku lama persis).

Menambah anggaran per-IP yang LEBIH KETAT untuk tiga pintu publik yang dulu hanya kena ember tulis umum (100/mnt):
  signup (register + resend-code)  5/menit + 20/jam per IP
  google (POST /api/auth/google)   10/menit per IP
  undangan (POST /api/invite/{token}/accept)  10/menit per IP
Kelebihan -> 429 + Retry-After, badan {error, code:"AUTH_LAJU", message (kalimat siap-tampil), retry_after, bucket}.
Login/refresh/dll TIDAK diubah (sudah di ember auth + penguncian akun). IP klien = utils.client_ip.get_client_ip: HANYA X-Real-IP
(ditulis nginx dari $remote_addr yang sudah dipulihkan dari CF-Connecting-IP); X-Forwarded-For / CF-Connecting-IP kiriman klien DIABAIKAN,
alamat Cloudflare/proxy bukan kunci."""
import re
from typing import List, Tuple

_ATURAN = [
    ("signup", "POST", re.compile(r"^/api/auth/signup/(register|resend-code)$"), [(5, 60), (20, 3600)]),
    ("google", "POST", re.compile(r"^/api/auth/google/?$"), [(10, 60)]),
    ("undangan", "POST", re.compile(r"^/api/invite/[^/]+/accept$"), [(10, 60)]),
]
_PESAN = {
    "signup": "Terlalu banyak percobaan daftar dari jaringan ini.",
    "google": "Terlalu banyak percobaan masuk dengan Google dari jaringan ini.",
    "undangan": "Terlalu banyak percobaan menerima undangan dari jaringan ini.",
}


def aturan_untuk(path: str, method: str) -> List[Tuple[str, int, int]]:
    """[(nama, maks, detik)] yang berlaku untuk permintaan ini; kosong bila bukan pintu auth publik."""
    for nama, m, pola, batas in _ATURAN:
        if method == m and pola.match(path):
            return [(nama, mx, win) for mx, win in batas]
    return []


def kunci_ip(client_ip: str, nama: str, detik: int) -> str:
    return f"ip:{client_ip}:laju:{nama}:{detik}"


def badan_429(nama: str, retry_after: int) -> dict:
    kalimat = f"{_PESAN[nama]} Coba lagi dalam {retry_after} detik."
    return {"error": _PESAN[nama], "code": "AUTH_LAJU", "message": kalimat, "retry_after": retry_after, "bucket": nama}
