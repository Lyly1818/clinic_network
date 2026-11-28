#!/usr/bin/env bash
# Build a bench on the pinned upstream versions (UPSTREAM=heads: the release-branch heads),
# install the apps in order on a fresh site, then run this app's tests.
#
# Usage: bench.sh <app under test> <app checkout>...   (checkouts in install order)
# Needs MariaDB on 127.0.0.1:3306 (root/root) and Redis on 13000 and 11000, as in ci.yml.
set -euo pipefail

app_under_test="$1"
shift
pins="$(dirname "$0")/../upstream-pins.env"
# shellcheck source=/dev/null
source "$pins"

if [[ "${UPSTREAM:-pinned}" == "heads" ]]; then
	FRAPPE_REF="$UPSTREAM_BRANCH" ERPNEXT_REF="$UPSTREAM_BRANCH" MARLEY_REF="$UPSTREAM_BRANCH"
fi
echo "frappe=$FRAPPE_REF erpnext=$ERPNEXT_REF marley=$MARLEY_REF"

pip install frappe-bench
bench init --skip-redis-config-generation --skip-assets \
	--frappe-branch "$FRAPPE_REF" --python "$(which python)" ~/frappe-bench
cd ~/frappe-bench

bench get-app --skip-assets --branch "$ERPNEXT_REF" https://github.com/frappe/erpnext
bench get-app --skip-assets --branch "$MARLEY_REF" https://github.com/earthians/marley
apps=(erpnext healthcare)
for checkout in "$@"; do
	bench get-app --skip-assets "$checkout"
	apps+=("$(basename "$checkout")")
done
bench setup requirements --dev

bench new-site --db-root-password root --admin-password admin test_site
# One app at a time, so a failure names the app that broke the install order.
for app in "${apps[@]}"; do
	bench --site test_site install-app "$app"
done
bench --site test_site list-apps

bench --site test_site set-config allow_tests true
bench --site test_site run-tests --app "$app_under_test"
