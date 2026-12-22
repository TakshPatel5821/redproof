#!/bin/sh
# A bug fix with a new test. Everything is green. Is the fix tested?   sh examples/demo.sh
set -e
root=$(cd "$(dirname "$0")/.." && pwd)
dir=$(mktemp -d); trap 'rm -rf "$dir"' EXIT; cd "$dir"
commit() { git add -A; git -c user.name=demo -c user.email=demo@example.com -c commit.gpgsign=false commit -qm "$1"; }
git init -q -b main

cat > shop.py <<'PY'
def total(prices, coupon=None):
    amount = sum(prices)
    if coupon == "HALF":
        amount = amount / 2
    return amount
PY
cat > test_shop.py <<'PY'
from shop import total

def test_total():
    assert total([10, 20]) == 30
PY
commit "Shop"

cat > shop.py <<'PY'
def total(prices, coupon=None):
    amount = sum(prices)
    if coupon and coupon.upper() == "HALF":
        amount = amount / 2
    return amount
PY
cat >> test_shop.py <<'PY'

def test_total_with_coupon():
    assert total([10, 20], coupon="HALF") == 15
PY
commit "Fix: accept coupons in lower case, with test"

echo '$ pytest'
python3 -m pytest -q -p no:cacheprovider
echo; echo '$ redproof'
PYTHONPATH="$root" python3 -m redproof --base HEAD~1 --head HEAD
