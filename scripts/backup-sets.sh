# backup-sets.sh — sourced by cloud-backup.sh and local-backup.sh.
#
# A backup set is a directory under backups/ named by its timestamp
# (YYYY-MM-DD_HHMMSS). Its AGE IS ITS NAME, never its mtime: on 2026-11-18
# something (a Syncthing resync or a copy) rewrote the mtimes of the August
# sets, so the `ls -t` rotation judged them newest and pruned thirteen
# November sets in their place. Archives (cloud/, cloud-final-preteardown-*)
# do not match the pattern and are never rotated.

# Timestamp-named sets in DIR, newest first (one bare name per line).
backup_sets_newest_first() {
  local dir="$1"
  ( cd "$dir" 2>/dev/null || exit 0
    for d in 20[0-9][0-9]-[0-9][0-9]-[0-9][0-9]_*/; do
      [ -d "$d" ] && printf '%s\n' "${d%/}"
    done ) | LC_ALL=C sort -r
}

# Newest set name in DIR, or empty.
newest_backup_set() {
  backup_sets_newest_first "$1" | head -1
}

# Remove all but the newest KEEP sets in DIR, printing each one removed.
prune_backup_sets() {
  local dir="$1" keep="$2" d
  backup_sets_newest_first "$dir" | tail -n +$((keep + 1)) | while read -r d; do
    [ -n "$d" ] || continue
    echo "pruning old backup set: $d/"
    rm -rf -- "${dir:?}/$d"
  done
}
