#!/usr/bin/env python3
"""Change a pool's asset settings, through a JSON file you edit.

  ./asset-config.py read  [FILE] [--force]   chain -> FILE
  ./asset-config.py build [FILE]             FILE -> unsigned XDRs
  ./asset-config.py apply                    finish queued changes (sends)

FILE defaults to assets.json; read won't overwrite it without
--force.  For each asset you can edit:

  enabled            false blocks new supply and borrow (repay and
                     withdraw still work) and stops its emissions
  supply_cap         in whole tokens, e.g. "1000000"
  c_factor           collateral factor, 0 to 1
  l_factor           liability factor, 0 to 1 (can't go back to 0)
  emissions.borrow   share of the pool's BLNT for borrowers / suppliers,
  emissions.supply   e.g. 0.3; 0 = none.  Relative weights: keep the
                     total at 1 so that they read as percentages.

build compares FILE with the chain, prints the differences, and writes one
XDR per change under xdr/ (Soroban allows one contract call per
transaction): one for each changed asset, plus one for the emissions.
Paste them into https://refractor.space.  They have consecutive sequence
numbers, so submit them IN ORDER, with no other multisig transaction in
between.  Interest rate settings are always kept as they are on chain.

Emissions take effect at the pool's next gulp_emissions.  Asset settings
are only QUEUED by the signed transaction: the pool enforces a 7 day wait,
after which "apply" (anyone can, no multisig) makes them live.  An asset
holds one queued change at a time.

Reads POOL and ADMIN from .env next to this script.  apply pays from the
stellar key $SOURCE (default xbull).
"""

import csv
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_FILE = HERE / "assets.json"
FEE = "10000000"                 # inclusion fee, stroops (1 XLM max)
SCALAR = 7                       # decimals of c_factor, l_factor and shares
SETUP = 6                        # pool status with no 7 day wait
TYPES = ("borrow", "supply")     # position = res_type; token id = index * 2 + res_type
FIELDS = ("enabled", "supply_cap", "c_factor", "l_factor")
NET = ["--network", "mainnet"]
WORKERS = 2                      # more than this gets rate limited by the public RPC


def log(*a):
    print(*a, file=sys.stderr, flush=True)


def die(msg):
    log(f"*** {msg}")
    sys.exit(1)


def load_env():
    path = HERE / ".env"
    if not path.is_file():
        die(f"missing {path} (must set POOL and ADMIN)")
    env = dict(re.findall(r"^\s*(\w+)=[\"']?([^\s\"'#]+)", path.read_text(), re.M))
    for k in ("POOL", "ADMIN"):
        if k not in env:
            die(f"{k} not set in {path}")
    return env["POOL"], env["ADMIN"]


# ---- stellar CLI

def stellar(*args, stdin=None, missing_ok=False):
    for delay in (2, 4, 8, 15, None):
        p = subprocess.run(["stellar", *args], input=stdin, capture_output=True, text=True)
        # rate limited: retry, except a send, which may have gone through
        if p.returncode == 0 or "`429`" not in p.stderr or "yes" in args or delay is None:
            break
        time.sleep(delay)
    if p.returncode:
        if missing_ok and "no matching contract data entries" in p.stderr:
            return None
        die(f"stellar {' '.join(args[:2])} failed:\n{p.stderr.strip()}")
    return p.stdout.strip()


def view(contract, *call):
    out = stellar("contract", "invoke", "--source-account", ADMIN, *NET,
                  "--send", "no", "--id", contract, "--", *call)
    return json.loads(out)


def stored(durability, *key):
    """A pool storage entry as JSON, or None if there isn't one."""
    out = stellar("contract", "read", *NET, "--id", POOL, "--durability", durability,
                  "--output", "string", *key, missing_ok=True)
    return out and json.loads(next(csv.reader([out]))[1])   # key,value,ttl,ttl


def queued_change(asset):
    key = stellar("xdr", "encode", "--type", "ScVal", stdin=json.dumps(
        {"vec": [{"symbol": "ResInit"}, {"address": asset}]}))
    return stored("temporary", "--key-xdr", key)


def chain_state():
    """(pool config, [reserve...]) with everything in raw on-chain units."""
    def reserve(asset):
        r = view(POOL, "get_reserve", "--asset", asset)
        name = view(asset, "symbol")
        r["name"] = "XLM" if name == "native" else name
        r["queued"] = queued_change(asset)
        return r

    with ThreadPoolExecutor(WORKERS) as ex:
        admin = ex.submit(view, POOL, "get_admin")
        config = ex.submit(view, POOL, "get_config")
        shares = ex.submit(stored, "persistent", "--key", "PoolEmis")
        assets = ex.submit(view, POOL, "get_reserve_list")
        if admin.result() != ADMIN:
            die(f"pool admin is {admin.result()}, expected {ADMIN}")
        reserves = list(ex.map(reserve, assets.result()))
    shares = shares.result() or {}
    for i, r in enumerate(reserves):
        if r["config"]["index"] != i:
            die(f"{r['name']}: index {r['config']['index']}, expected {i}")
        r["shares"] = [int(shares.get(str(i * 2 + t), 0)) for t in range(2)]
    return config.result(), reserves


# ---- units

def human(raw, decimals):
    s = f"{Decimal(int(raw)).scaleb(-decimals):f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def raw(value, decimals, what, top=None):
    try:
        if isinstance(value, bool):
            raise ValueError
        d = Decimal(str(value))
        n = d.scaleb(decimals)
        if not d.is_finite() or n != int(n) or abs(n) >= 10 ** 27:
            raise ValueError
    except (InvalidOperation, ValueError):
        die(f"{what}: bad number {value!r} (at most {decimals} decimals)")
    if d < 0 or (top is not None and d > top):
        die(f"{what}: {value} is out of range" + (f" (0 to {top})" if top else ""))
    return int(n)


def editable(r):
    """The part of a reserve that goes in the file."""
    c = r["config"]
    return {
        "name": r["name"],
        "asset": r["asset"],
        "enabled": c["enabled"],
        "supply_cap": human(c["supply_cap"], c["decimals"]),
        "c_factor": float(human(c["c_factor"], SCALAR)),
        "l_factor": float(human(c["l_factor"], SCALAR)),
        "emissions": {t: float(human(s, SCALAR)) for t, s in zip(TYPES, r["shares"])},
    }


def parse_asset(a, r):
    """File entry -> (wanted settings, wanted shares), in raw units."""
    n = r["name"]
    want = editable(r)
    if a.keys() != want.keys():
        die(f"{n}: missing or unknown fields: {', '.join(sorted(a.keys() ^ want.keys()))}")
    em = a["emissions"]
    if not isinstance(em, dict) or em.keys() != set(TYPES):
        die(f"{n}: emissions must have exactly: {', '.join(TYPES)}")
    if not isinstance(a["enabled"], bool):
        die(f"{n}: enabled must be true or false")
    if a["name"] != n:
        die(f"{a['asset']} is {n} on chain, but {a['name']!r} in the file")
    settings = {
        "enabled": a["enabled"],
        "supply_cap": str(raw(a["supply_cap"], r["config"]["decimals"], f"{n} supply_cap")),
        "c_factor": raw(a["c_factor"], SCALAR, f"{n} c_factor", 1),
        "l_factor": raw(a["l_factor"], SCALAR, f"{n} l_factor", 1),
    }
    if settings["l_factor"] == 0 and r["config"]["l_factor"] != 0:
        die(f"{n}: the pool doesn't allow l_factor to go back to 0")
    return settings, [raw(em[t], SCALAR, f"{n} emissions.{t}") for t in TYPES]


def show(field, value, decimals):
    if field == "enabled":
        return str(value).lower()
    return human(value, decimals if field == "supply_cap" else SCALAR)


def diff(old, new, decimals):
    return [f"{f}: {show(f, old[f], decimals)} -> {show(f, new[f], decimals)}"
            for f in FIELDS if str(old[f]) != str(new[f])]


def when(ts):
    return time.strftime("%F %H:%M %Z", time.localtime(int(ts)))


# ---- commands

def cmd_read(path, force):
    if path.exists() and not force:
        die(f"{path} exists; --force to overwrite it (edits in it will be lost)")
    _, reserves = chain_state()
    doc = {"pool": POOL, "assets": [editable(r) for r in reserves]}
    path.write_text(json.dumps(doc, indent=2) + "\n")
    log(f"wrote {len(reserves)} assets to {path}")
    for r in reserves:
        if r["queued"]:
            q, c = r["queued"], r["config"]
            changes = ", ".join(diff(c, q["new_config"], c["decimals"])) or "other settings"
            log(f"note: {r['name']} already has a queued change, not in the file "
                f"(unlocks {when(q['unlock_time'])}): {changes}")


def cmd_build(path):
    try:
        doc = json.loads(path.read_text(), parse_float=Decimal)
        listed = {a["asset"]: a for a in doc["assets"]}
        pool = doc["pool"]
    except FileNotFoundError:
        die(f"no {path}; run: {sys.argv[0]} read")
    except (ValueError, KeyError, TypeError) as e:
        die(f"{path} is not valid: {e!r}")
    if pool != POOL:
        die(f"{path} is for pool {pool}, .env has {POOL}")

    config, reserves = chain_state()
    if len(listed) != len(doc["assets"]) or listed.keys() != {r["asset"] for r in reserves}:
        die("the file must list each of the pool's assets exactly once "
            "(this script can't add or remove assets; use enabled: false)")

    calls, warnings, shares, old_shares, enabled = [], [], [], [], {}
    for r in reserves:
        n, c, d = r["name"], r["config"], r["data"]
        settings, want_shares = parse_asset(listed[r["asset"]], r)
        enabled[n] = settings["enabled"]
        old_shares += [(n, t, s) for t, s in zip(TYPES, r["shares"])]
        shares += [(n, t, s) for t, s in zip(TYPES, want_shares)]

        new = {**c, **settings}
        changes = diff(c, new, c["decimals"])
        q = r["queued"]
        if q and changes and {k: str(v) for k, v in q["new_config"].items()} == \
                {k: str(v) for k, v in new.items()}:
            log(f"{n}: already queued, unlocks {when(q['unlock_time'])}; skipped")
            continue
        if q and changes:
            die(f"{n} already has a different queued change (unlocks {when(q['unlock_time'])}); "
                "it must be applied, or cancelled with cancel_set_reserve, first")
        if q:
            warnings.append(f"{n} is unchanged in the file, but has a queued change on chain")
        if not changes:
            continue
        log(f"{n}")
        for line in changes:
            log(f"    {line}")
        supplied = int(d["b_supply"]) * int(d["b_rate"]) // 10 ** 12
        if int(new["supply_cap"]) < supplied:
            warnings.append(f"{n}: cap is below current supply ({human(supplied, c['decimals'])}); "
                            "new supply is blocked until it falls")
        if new["c_factor"] < c["c_factor"] or new["l_factor"] < c["l_factor"]:
            warnings.append(f"{n}: a lower c_factor/l_factor can make existing "
                            "borrowers liquidatable as soon as it is applied")
        calls.append((n, ["queue_set_reserve", "--asset", r["asset"],
                          "--metadata", json.dumps(new)]))

    if shares != old_shares:
        log("emissions")
        for (n, t, new), (_, _, old) in zip(shares, old_shares):
            if new != old:
                log(f"    {n} {t}: {human(old, SCALAR)} -> {human(new, SCALAR)}")
        total = sum(s for _, _, s in shares)
        if total != 10 ** SCALAR:
            warnings.append(f"emission shares add up to {human(total, SCALAR)}, not 1; "
                            "the pool splits by share / total")
        meta = [{"res_index": i // 2, "res_type": i % 2, "share": s}
                for i, (_, _, s) in enumerate(shares) if s]
        calls.append(("emissions", ["set_emissions_config", "--res_emission_metadata",
                                    json.dumps(meta)]))
    if not any(s and enabled[n] for n, _, s in shares):
        warnings.append("no enabled asset has an emission share: gulp_emissions will fail")
    for n in dict.fromkeys(n for n, _, s in shares if s and not enabled[n]):
        warnings.append(f"{n} is disabled but has an emission share; once disabled, "
                        "its share goes to the others")

    log()
    for w in warnings:
        log(f"warning: {w}")
    if not calls:
        log("nothing to build")
        return

    def make(call):
        tx = stellar("contract", "invoke", "--source-account", ADMIN, *NET, "--build-only",
                     "--inclusion-fee", FEE, "--id", POOL, "--", *call[1])
        tx = stellar("tx", "simulate", *NET, "--source-account", ADMIN, stdin=tx)
        return json.loads(stellar("tx", "decode", stdin=tx))

    with ThreadPoolExecutor(WORKERS) as ex:
        txs = list(ex.map(make, calls))
    first = min(int(t["tx"]["tx"]["seq_num"]) for t in txs)
    xdrs = []
    for i, t in enumerate(txs):
        t["tx"]["tx"]["seq_num"] = str(first + i)
        xdrs.append(stellar("tx", "encode", stdin=json.dumps(t)))

    # a new directory per build, so XDRs from different builds never mix
    out = HERE / "xdr" / time.strftime("assets-%Y%m%d-%H%M%S")
    out.mkdir(parents=True)
    for i, ((n, call), xdr) in enumerate(zip(calls, xdrs)):
        f = out / f"{i + 1}-{n}.xdr"
        f.write_text(xdr + "\n")
        log(f"\n== {i + 1}/{len(calls)}  {n}: {call[0]}  (seq {first + i}, {f})")
        print(xdr, flush=True)
    log("\nPaste into Refractor and submit IN ORDER, each after the previous one lands.")
    log("If another multisig transaction lands first, build again.")
    if any(call[0] == "queue_set_reserve" for _, call in calls):
        wait = "" if config["status"] == SETUP else "7 days after they land, "
        log(f"Asset settings are only queued: {wait}run: {sys.argv[0]} apply")


def cmd_apply():
    source = os.environ.get("SOURCE", "xbull")
    _, reserves = chain_state()
    pending = [r for r in reserves if r["queued"]]
    if not pending:
        log("nothing queued")
    for r in pending:
        n, c, q = r["name"], r["config"], r["queued"]
        log(f"{n}: unlocks {when(q['unlock_time'])}")
        for line in diff(c, q["new_config"], c["decimals"]) or ["(other settings only)"]:
            log(f"    {line}")
        if int(q["unlock_time"]) > time.time():
            log("    not yet")
            continue
        if input(f"apply {n} now, from {source}? [y/N] ") != "y":
            continue
        stellar("contract", "invoke", "--source-account", source, *NET, "--send", "yes",
                "--inclusion-fee", FEE, "--id", POOL, "--", "set_reserve", "--asset", r["asset"])
        got = view(POOL, "get_reserve", "--asset", r["asset"])["config"]
        left = diff(got, q["new_config"], c["decimals"])
        if left:
            die(f"{n}: sent, but the chain doesn't match: {', '.join(left)}")
        log("    applied")


def main():
    global POOL, ADMIN
    args = sys.argv[1:]
    force = "--force" in args
    args = [a for a in args if a != "--force"]
    cmd = args[0] if args else ""
    path = Path(args[1]) if len(args) == 2 else DEFAULT_FILE
    if (cmd not in ("read", "build", "apply") or len(args) > (1 if cmd == "apply" else 2)
            or any(a.startswith("-") for a in args) or (force and cmd != "read")):
        log(__doc__.strip())
        sys.exit(2)
    POOL, ADMIN = load_env()
    if cmd == "read":
        cmd_read(path, force)
    elif cmd == "build":
        cmd_build(path)
    else:
        cmd_apply()


if __name__ == "__main__":
    main()
