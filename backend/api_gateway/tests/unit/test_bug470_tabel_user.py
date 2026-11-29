"""BUG-470: tidak ada kueri ke tabel `users` (tak ada di DB; tabel pengguna = "User", id TEXT). Kueri baru diukur EXPLAIN di DB nyata 29 Nov;
kueri lama -> 'relation "users" does not exist' / 'column "action" does not exist' (kontrol merah)."""
import pathlib
import re

APP = pathlib.Path(__file__).parents[2] / "app"


def test_tanpa_tabel_users_di_gateway():
    salah = [f"{p.relative_to(APP)}:{i}" for p in APP.rglob("*.py") for i, l in enumerate(p.read_text().splitlines(), 1)
             if re.search(r"\b(FROM|JOIN|INTO|UPDATE)\s+users\b", l)]
    assert salah == [], salah


def test_aktivitas_bayar_tagihan_kolom_audit_camelcase():
    t = (APP / "routers" / "bill_payments.py").read_text()
    assert '"eventType" AS action' in t and '"createdAt" AS created_at' in t and 'audit_logs."userId"' in t
