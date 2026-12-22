#!/bin/bash
# EMERGENCY: build an unsigned set_status transaction for the YieldBlent
# pool, for the admin multisig to sign in Refractor.
#
#   ./set-status-yieldblent.sh [STATUS] | xclip -sel clip
#
# STATUS (default 4):
#   4  admin frozen  - supply and borrow disabled; repay, withdraw and
#                      liquidations still work
#   2  admin on ice  - borrowing disabled, everything else works
#   0  admin active  - normal operation (needs the backstop threshold met)
#
# Reads the addresses from .env next to this script:
#   POOL=C...    pool contract
#   ADMIN=G...   pool admin (the multisig), used as the tx source
#
# Prints the simulated, unsigned transaction XDR on stdout (everything
# else on stderr); paste it into https://refractor.space, the multisig
# signers sign, Refractor submits.  The multisig is the tx source and the
# pool admin, so its signature on the envelope authorizes set_status.
#
# The XDR uses the multisig's next sequence number and a ledger bound from
# simulation: rebuild it if it sits unsigned for long, or if another
# multisig transaction lands first.

set -eo pipefail

FEE=10000000                     # inclusion fee, stroops (1 XLM max; outbid congestion)
STATUS=${1:-4}

log() { echo "$@" >&2; }
die() { log "*** $*"; exit 1; }

ENV_FILE="$(cd "$(dirname "$0")" && pwd)/.env"
[ -f "$ENV_FILE" ] || die "missing $ENV_FILE (must set POOL and ADMIN)"
unset POOL ADMIN                 # only trust the file, not the caller's environment
. "$ENV_FILE"
[ -n "$POOL" ] || die "POOL not set in $ENV_FILE"
[ -n "$ADMIN" ] || die "ADMIN not set in $ENV_FILE"

case "$STATUS" in
    0) NAME="admin active" ;;
    2) NAME="admin on ice" ;;
    4) NAME="admin FROZEN" ;;
    *) die "status must be 0, 2 or 4 (got '$STATUS')" ;;
esac

view() {
    stellar contract invoke --quiet --source-account $ADMIN --network mainnet \
        --send no --id $POOL -- "$@" 2>/dev/null | tail -1
}

A=$(view get_admin | tr -d '"') || true
[ "$A" = "$ADMIN" ] || die "pool admin is '$A', expected $ADMIN"
log "pool $POOL"
log "config now: $(view get_config)"

XDR=$(stellar contract invoke --source-account $ADMIN --network mainnet --build-only \
        --inclusion-fee $FEE --id $POOL -- set_status --pool_status $STATUS \
      | stellar tx simulate --network mainnet --source-account $ADMIN) \
    || die "build/simulate failed"

log
log "set_status $STATUS ($NAME), source $ADMIN"
log "paste into Refractor:"
echo "$XDR"
log
log "After it lands, get_config should show \"status\":$STATUS"
