#!/usr/bin/env bash
# Build a bench on the pinned upstream versions (UPSTREAM=heads: the release-branch heads),
# install the apps in order on a fresh site, then run this app's tests.
#
# Usage: bench.sh <app under test> <app checkout>...   (checkouts in install order)
# RUN_TESTS overrides the test command (default: run-tests).
# Needs MariaDB on 127.0.0.1:3306 (root/root) and Redis on 13000 and 11000, as in ci.yml.
set -euo pipefail

app_under_test="$1"
shift
pins="$(dirname "$0")/../upstream-pins.env"
# shellcheck source=/dev/null
source "$pins"

if [[ "${UPSTREAM:-pinned}" == "heads" ]]; then
	FRAPPE_REF="$UPSTREAM_BRANCH" ERPNEXT_REF="$UPSTREAM_BRANCH" MARLEY_REF="$UPSTREAM_BRANCH"
	FRAPPE_WHATSAPP_REF=master
fi
echo "frappe=$FRAPPE_REF erpnext=$ERPNEXT_REF marley=$MARLEY_REF frappe_whatsapp=$FRAPPE_WHATSAPP_REF"

pip install frappe-bench
bench init --skip-redis-config-generation --skip-assets \
	--frappe-branch "$FRAPPE_REF" --python "$(which python)" ~/frappe-bench
cd ~/frappe-bench

bench get-app --skip-assets --branch "$ERPNEXT_REF" https://github.com/frappe/erpnext
bench get-app --skip-assets --branch "$MARLEY_REF" https://github.com/earthians/marley
# frappe_whatsapp is pinned to a commit: clone it, name the commit as a branch, get the app from
# that clone (specs/036-messaging).
git clone --quiet "$FRAPPE_WHATSAPP_REPO" /tmp/frappe_whatsapp
git -C /tmp/frappe_whatsapp checkout --quiet -B pinned "$FRAPPE_WHATSAPP_REF"
bench get-app --skip-assets --branch pinned /tmp/frappe_whatsapp
apps=(erpnext healthcare frappe_whatsapp)
for checkout in "$@"; do
	bench get-app --skip-assets "$checkout"
	apps+=("$(basename "$checkout")")
done
bench setup requirements --dev

bench new-site --db-root-password root --admin-password admin test_site
# Throwaway master key for per-clinic encryption tests (never a real key).
bench --site test_site set-config clinic_master_key "$(python -c 'import base64, os; print(base64.b64encode(os.urandom(32)).decode())')"
# One app at a time, so a failure names the app that broke the install order.
for app in "${apps[@]}"; do
	bench --site test_site install-app "$app"
done
bench build
bench --site test_site list-apps

bench --site test_site set-config allow_tests true
# Frappe refuses new Users past 60 an hour ("Throttled"); the test fixtures create more.
bench --site test_site set-config --parse throttle_user_limit 100000
# shellcheck disable=SC2086  # RUN_TESTS is a command plus its options
bench --site test_site ${RUN_TESTS:-run-tests} --app "$app_under_test"
