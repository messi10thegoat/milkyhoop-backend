#!/bin/bash
# window_cek_komit.sh <repo> <sha-LIVE> <calon> <item#>  (pagar MASTER 8 Des 2026; dipanggil window_item.sh sebelum gerbang/restart)
# Cetak SEMUA komit LIVE..calon (juga ke kejadian-be.log); rc=11 bila rentang memuat migrasi V*.sql (selain _ROLLBACK) yang belum 'applied' di schema_migrations.
R=$1; DARI=$2; KE=$3; N=$4
LOG=${WCK_LOG:-/root/logs/kejadian-be.log}; P=${MIG_PG:-milkyhoop-dev-postgres-1}; DB=${MIG_DB:-milkydb}
tanya(){ docker exec "$P" sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" exec psql -U postgres -d "$0" -v ON_ERROR_STOP=1 -Atc "$1"' "$DB" "$1"; }
komit=$(git -C "$R" log --format='%h %an %s' "$DARI..$KE") || { echo "KOMIT-IKUT $N: git log gagal"; exit 11; }
echo "KOMIT-IKUT $N ($(git -C "$R" rev-parse --short "$DARI")..$(git -C "$R" rev-parse --short "$KE")):"; echo "$komit" | sed 's/^/  /'
mkdir -p "$(dirname "$LOG")"; echo "[$(TZ=Asia/Jakarta date '+%Y-%m-%d %H:%M') WIB] window_item: KOMIT-IKUT $N $(echo "$komit" | cut -c1-90 | tr '\n' ';')" >> "$LOG"
berkas=$(git -C "$R" diff --name-only --diff-filter=AMR "$DARI" "$KE" -- backend/migrations) || { echo "KOMIT-IKUT $N: git diff gagal"; exit 11; }
kurang=""
for f in $(echo "$berkas" | grep -E '^backend/migrations/V[0-9]+__[A-Za-z0-9_]+\.sql$' | grep -v '_ROLLBACK\.sql$'); do
  b=${f##*/}
  case " ${KODE_DULU:-} " in *" $b "*) echo "KODE_DULU: $b sengaja diterapkan SESUDAH window"; echo "$(date -Iseconds) item=$N KODE_DULU $b" >> "$LOG"; continue;; esac
  n=$(${WCK_TANYA:-tanya} "select count(*) from schema_migrations where version='$b' and status='applied'") || { echo "MIGRASI $b: kueri gagal"; exit 11; }
  [ "$n" -ge 1 ] 2>/dev/null || kurang="$kurang $b"
done
[ -z "$kurang" ] || { echo "MIGRASI BELUM APPLY:$kurang -- dulu: MIG_MAIN=<worktree> apply_mig.sh <berkas>; migrasi yang memang butuh kode dulu: KODE_DULU=\"<berkas>\""; exit 11; }
echo "MIGRASI-OK $N"
