# GET /api/payroll summary — uji PG14 sintetis (tanpa data produksi, tanpa pg_dump)
- `jalan.sh <worktree> <folder-ini>`: Postgres 14 kosong sekali-pakai (tmpfs) + `skema.sql` minimal + baris sintetis di `uji.py` (12 kasus).
- `sabotase.sh <worktree-sekali-pakai> <folder-ini>`: baseline + 2 sabotase (hapus filter voided / hapus filter daftar) di lapis unit dan PG; harus MERAH.
- Jalankan di server lewat antre-server (SIBUK/SELESAI-SERVER). Hasil 11 Des 2026: baseline unit 14 + PG 12/12; sabotase a 5 gagal / PG 7/12; b 8 gagal / PG 3/12.
