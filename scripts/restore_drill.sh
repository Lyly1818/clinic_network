#!/usr/bin/env bash
# Restore drill (spec 7 "quarterly restore drill, including restoring a single clinic from a backup
# copy"; spec 11 "Back up production; confirm it restores on staging"). Runbook:
# docs/operations/backup-restore.md. Contract: specs/010-restore/contracts/restore.md.
#
# Run from the bench directory (frappe-bench), by a person or by CI:
#
#   scripts/restore_drill.sh --site <site> --company "<Company of one clinic>" [options]
#
#   --site NAME          site to back up (or whose backup is given with --backup)
#   --company NAME       the clinic restored in the drill (not Archived)
#   --scratch NAME       scratch site to create and drop (default: restore-drill.localhost);
#                        its name must contain "drill", and it must not exist yet
#   --backup PREFIX      use an existing backup instead of taking one: the path without the
#                        suffix, e.g. sites/<site>/private/backups/20261201_020000-site
#                        (…-database[-enc].sql.gz, …-files[-enc].tar, …-private-files[-enc].tar)
#   --keep               keep the scratch site and the work folder (for a person to look at)
#   --allow-key-in-config  don't fail when the backed-up site config holds the clinic master key
#                        (development benches only; see the runbook)
#
# Environment:
#   DB_ROOT_PASSWORD        MariaDB root password (to create and drop the scratch site). Secrets
#                           never go on a command line (review L5): this one is written, with the
#                           scratch site's admin password, into the scratch site's own config (0600)
#                           and gpg reads the backup passphrase from a 0600 file in the work folder.
#   CLINIC_MASTER_KEY       the master key (from the KMS); never stored with the backups. On a
#                           development bench whose site config holds it, it is read from there.
#   BACKUP_ENCRYPTION_KEY   passphrase of encrypted backups (`encrypt_backup`), if they are
#
# Steps: back up the site (or take the given backup); check its config holds no master key (a
# given backup without its site config fails: the check can't be made);
# decrypt it; create the scratch site and restore the backup there with its files; mark it a
# drill site; fingerprint every clinic; extract the clinic; wipe the clinic on the scratch site;
# dry run; restore; fingerprint every clinic again: each must be what the backup held, byte for
# byte; drop the scratch site and the work folder. Exit 0 only if every step passed.

set -euo pipefail

SITE="" COMPANY="" SCRATCH="restore-drill.localhost" BACKUP="" KEEP=0 ALLOW_KEY=0
while [[ $# -gt 0 ]]; do
	case "$1" in
	--site) SITE="$2"; shift 2 ;;
	--company) COMPANY="$2"; shift 2 ;;
	--scratch) SCRATCH="$2"; shift 2 ;;
	--backup) BACKUP="$2"; shift 2 ;;
	--keep) KEEP=1; shift ;;
	--allow-key-in-config) ALLOW_KEY=1; shift ;;
	*) echo "Unknown option: $1" >&2; exit 2 ;;
	esac
done

die() { echo "DRILL FAILED: $*" >&2; exit 1; }
step() { echo "== $*"; }

[[ -n "$SITE" && -n "$COMPANY" ]] || die "--site and --company are required"
[[ -d "sites/$SITE" ]] || die "run from the bench directory; no site $SITE"
[[ "$SCRATCH" == *drill* ]] || die "the scratch site's name must contain 'drill' (it is dropped at the end)"
[[ ! -e "sites/$SCRATCH" ]] || die "sites/$SCRATCH exists: drop it first, or pick another --scratch"
[[ -n "${DB_ROOT_PASSWORD:-}" ]] || die "DB_ROOT_PASSWORD is not set"

WORK="$(mktemp -d "${TMPDIR:-/tmp}/restore-drill.XXXXXX")"
chmod 700 "$WORK"
cleanup() {
	if [[ "$KEEP" == 1 ]]; then
		[[ -f "sites/$SCRATCH/site_config.json" ]] && strip_secrets "sites/$SCRATCH/site_config.json"
		echo "Kept: scratch site $SCRATCH and $WORK (backup copies: delete them when done)"
		return
	fi
	if [[ -e "sites/$SCRATCH" ]]; then
		# the root password comes from the scratch site's own config, not the command line
		bench drop-site "$SCRATCH" --force --no-backup --archived-sites-path "$WORK/archived" \
			>/dev/null 2>&1 || echo "Could not drop $SCRATCH" >&2
	fi
	if [[ -f "sites/$SCRATCH/site_config.json" ]]; then
		strip_secrets "sites/$SCRATCH/site_config.json"
		echo "sites/$SCRATCH is still there: remove it and its database by hand" >&2
	fi
	rm -rf "$WORK"
}
trap cleanup EXIT
strip_secrets() { # strip_secrets <site_config.json>: drop the drill's passwords from a kept site
	python3 -c 'import json,sys; p=sys.argv[1]; c=json.load(open(p)); [c.pop(k, None) for k in ("root_password", "admin_password")]; json.dump(c, open(p, "w"), indent=1)' "$1"
}

# The JSON a `bench execute` printed: its last line.
run() { # run <site> <method> <kwargs-json>
	bench --site "$1" execute "$2" --kwargs "$3" | tail -n 1
}
json_get() { # json_get <json> <python expression on d>
	python3 -c 'import json,sys; d=json.loads(sys.argv[1]); print(eval(sys.argv[2]))' "$1" "$2"
}
kwargs() { # kwargs key value [key value ...]: a Python dict literal for bench execute
	python3 -c 'import sys; a=sys.argv[1:]; print(repr(dict(zip(a[::2], a[1::2]))))' "$@"
}

# --- 1. the backup
if [[ -z "$BACKUP" ]]; then
	step "Backing up $SITE (with files)"
	bench --site "$SITE" backup --with-files --backup-path "$WORK/backup" >/dev/null
	BACKUP="$(ls "$WORK"/backup/*-database*.sql.gz | head -n 1)"
	BACKUP="${BACKUP%-database*}"
fi
db="$(ls "$BACKUP"-database*.sql.gz 2>/dev/null | head -n 1)" || true
pub="$(ls "$BACKUP"-files*.t*z* "$BACKUP"-files*.tar 2>/dev/null | head -n 1)" || true
priv="$(ls "$BACKUP"-private-files*.t*z* "$BACKUP"-private-files*.tar 2>/dev/null | head -n 1)" || true
conf="$(ls "$BACKUP"-site_config_backup*.json 2>/dev/null | head -n 1)" || true
[[ -n "$db" ]] || die "no database backup at $BACKUP-database*.sql.gz"
[[ -n "$pub" && -n "$priv" ]] || die "the backup has no files tarballs (take it with --with-files)"

# Encrypted backups (`encrypt_backup`): decrypted into the work folder only.
plain() { # plain <file>: path of a decrypted copy (or the file itself)
	if [[ "$1" == *-enc* ]]; then
		[[ -n "${BACKUP_ENCRYPTION_KEY:-}" ]] || die "$1 is encrypted: set BACKUP_ENCRYPTION_KEY"
		local out pass="$WORK/gpg-passphrase"
		out="$WORK/plain-$(basename "${1/-enc/}")"
		[[ -f "$pass" ]] || (umask 077 && printf '%s' "$BACKUP_ENCRYPTION_KEY" >"$pass")
		gpg --batch --yes --quiet --pinentry-mode loopback --passphrase-file "$pass" \
			-o "$out" -d "$1" || die "can't decrypt $1"
		echo "$out"
	else
		echo "$1"
	fi
}

# --- 2. the master key is not with the backups
[[ -n "$conf" ]] || die "no site config backup at $BACKUP-site_config_backup*.json: can't check the master key isn't in it"
if [[ -n "$conf" ]]; then
	# Frappe never encrypts the site config copy, though its name gets "-enc" (runbook section 2)
	if python3 -c 'import json,sys; sys.exit(0 if json.load(open(sys.argv[1])).get("clinic_master_key") else 1)' "$conf"; then
		[[ "$ALLOW_KEY" == 1 ]] || die "the backed-up site config holds clinic_master_key: the master key must live in the KMS / environment, not with the backups (runbook)"
		echo "WARNING: the backed-up site config holds clinic_master_key (allowed by --allow-key-in-config)"
	fi
fi
if [[ -z "${CLINIC_MASTER_KEY:-}" ]]; then
	CLINIC_MASTER_KEY="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("clinic_master_key") or "")' "sites/$SITE/site_config.json")"
	[[ -n "$CLINIC_MASTER_KEY" ]] || die "CLINIC_MASTER_KEY is not set"
	echo "WARNING: CLINIC_MASTER_KEY read from sites/$SITE/site_config.json (development bench)"
fi
export CLINIC_MASTER_KEY

# --- 3. restore the backup on a scratch site
step "Restoring the backup on scratch site $SCRATCH"
db_plain="$(plain "$db")"
pub_plain="$(plain "$pub")"
priv_plain="$(plain "$priv")"
# The scratch site's own config, 0600, holds the passwords bench needs (root, and a random admin
# password): bench reads them from there, so none goes on a command line.
mkdir -p "sites/$SCRATCH"
(umask 077 && python3 -c 'import json, os, secrets, sys
json.dump({
	"db_name": "_drill" + secrets.token_hex(8),
	"db_password": secrets.token_urlsafe(24),
	"root_password": os.environ["DB_ROOT_PASSWORD"],
	"admin_password": secrets.token_urlsafe(24),
}, open(sys.argv[1], "w"))' "sites/$SCRATCH/site_config.json")
bench new-site "$SCRATCH" --force </dev/null >/dev/null
# Before the data arrives: a copy of the site must never run jobs or send mail.
bench --site "$SCRATCH" set-config pause_scheduler 1 >/dev/null
bench --site "$SCRATCH" set-config mute_emails 1 >/dev/null
bench --site "$SCRATCH" set-config restore_drill_site 1 >/dev/null
bench --site "$SCRATCH" restore "$db_plain" --with-public-files "$pub_plain" \
	--with-private-files "$priv_plain" --force </dev/null >/dev/null

# --- 4. fingerprint, extract, wipe, dry run, restore, fingerprint
step "Fingerprinting every clinic as the backup holds it"
run "$SCRATCH" clinic_network.data.restore.fingerprints "{}" >"$WORK/before.json"
python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); sys.exit(0 if sys.argv[2] in d else 1)' \
	"$WORK/before.json" "$COMPANY" || die "$COMPANY is not a clinic in the backup"

step "Checking the master key opens $COMPANY's data key from the backup"
key="$(run "$SCRATCH" clinic_network.data.restore.key_check "$(kwargs company "$COMPANY")")"
[[ "$(json_get "$key" 'd["unwraps"]')" == "True" ]] || die "the master key doesn't unwrap $COMPANY's data key: wrong CLINIC_MASTER_KEY, or a backup of another site"

step "Extracting $COMPANY"
source_name="drill-extract.zip"
run "$SCRATCH" clinic_network.data.restore.extract "$(kwargs company "$COMPANY" name "$source_name")" >/dev/null

step "Wiping $COMPANY on the scratch site"
run "$SCRATCH" clinic_network.data.restore.drill_wipe "$(kwargs company "$COMPANY")" >"$WORK/wiped.json"
echo "   wiped: $(cat "$WORK/wiped.json")"

step "Dry run"
check="$(run "$SCRATCH" clinic_network.data.restore.check_now "$(kwargs company "$COMPANY" source "$source_name")")"
status="$(json_get "$check" 'd["status"]')"
echo "   refusals: $(json_get "$check" 'd["report"].get("refusals")')"
echo "   files: $(json_get "$check" 'd["report"].get("files")')"
[[ "$status" == "Ready" ]] || die "dry run status $status"
decrypts="$(json_get "$check" 'd["report"]["ciphertext"]["decrypts"]')"
if [[ "$decrypts" == "0" ]]; then
	echo "   NOTE: $COMPANY holds no encrypted values: the master key is proven by unwrapping its data key"
	echo "         only; pick a clinic with encrypted fields to prove stored values decrypt."
else
	echo "   encrypted values that decrypt with the master key: $decrypts"
fi

step "Restore"
log="$(json_get "$check" 'd["log"]')"
done_="$(run "$SCRATCH" clinic_network.data.restore.restore_now "$(kwargs log "$log")")"
status="$(json_get "$done_" 'd["status"]')"
[[ "$status" == "Restored" ]] || die "restore status $status ($(json_get "$done_" 'd["error"]'))"
echo "   rows restored: $(json_get "$done_" 'sum(v for k, v in d["restored"].items() if k != "files_written")'), files written: $(json_get "$done_" 'd["restored"].get("files_written", 0)')"

step "Comparing every clinic with the backup"
run "$SCRATCH" clinic_network.data.restore.fingerprints "{}" >"$WORK/after.json"
if ! python3 - "$WORK/before.json" "$WORK/after.json" "$COMPANY" <<'PY'
import json, sys
before, after, company = json.load(open(sys.argv[1])), json.load(open(sys.argv[2])), sys.argv[3]
bad = sorted(c for c in set(before) | set(after) if before.get(c) != after.get(c))
for c in sorted(before):
	fp = before[c]
	rows = sum(n for n, _h in fp["records"].values())
	mark = "DIFFERENT" if c in bad else "identical"
	print(f"   {c}: {rows} rows, {fp['files'][0]} files: {mark}{' (restored)' if c == company else ''}")
sys.exit(1 if bad else 0)
PY
then
	die "fingerprints differ"
fi
echo "DRILL PASSED: $COMPANY restored from the backup; every clinic byte for byte as backed up"
