#!/usr/bin/env python3
"""A progress round's two claims: `progress` while it chooses, `progress-report/<roadmap>` while it writes.

Claims.narrow_global_work with a stubbed claim.sh and a real local lock: the new key is taken before
the old one is released; a new key held elsewhere (by a sibling on this host, or by another worker's
lease) leaves the old claim as it was; a lease that cannot be registered is still an exchange, on the
local lock alone. Then Claims.live_under and `claim.sh list --full <prefix>` against a real bare
repository standing in for the namespace: only keys under the prefix, only unexpired leases, and None
when the namespace cannot be read.

Exit 0 = all assertions hold; 1 = a mismatch.
"""

import os
import subprocess
import sys
import tempfile
import types
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

TMP = Path(tempfile.mkdtemp(prefix="progress-area-claims-"))
os.environ["TAUCETI_LOCAL_CLAIMS_DIR"] = str(TMP / "locks")
for var in ("TAUCETI_CLAIM_KEY", "TAUCETI_CLAIM_REPO", "TAUCETI_CLAIM_HELD", "CLAIM_REPO", "TAUCETI_GATE_DIR"):
    os.environ.pop(var, None)

import tauceti_worker as tc  # noqa: E402
from tauceti_worker import local_claims as lc  # noqa: E402

fails = 0


def check(name, cond, detail=""):
    global fails
    fails += not cond
    print(f"[{'OK ' if cond else 'BAD'}] {name}" + (f"  [{detail}]" if detail and not cond else ""))


ST = {"calls": [], "script": [], "heartbeat": []}
real_run_claim_sh = tc.round.run_claim_sh


def fake_claim_sh(args, claim_repo):
    ST["calls"].append(tuple(args[:2]))
    return ST["script"].pop(0) if ST["script"] else 0


tc.round.run_claim_sh = fake_claim_sh
tc.round.claims_repo = lambda: "alice/tauceti-claims"
tc.round.Claims.start_heartbeat = lambda self, key, repo: ST["heartbeat"].append(key)
tc.round.log = lambda msg: None
cfg = types.SimpleNamespace(wid="worker-A")
ctx = types.SimpleNamespace(add_cleanup=lambda fn: None)


def choosing(script):
    """A round that holds `progress`, with claim.sh's next verdicts scripted."""
    ST["script"][:] = [0]
    claims = tc.round.Claims(cfg, ctx)
    assert claims.begin_global_work("progress") == 0
    ST["calls"].clear()
    ST["heartbeat"].clear()
    ST["script"][:] = script
    return claims


def locally_held(key) -> bool:
    probe = lc.LocalLease.acquire(key, "probe")
    if probe is None:
        return True
    probe.release()
    return False


# ---- 1. the exchange: the roadmap's key first, then the bare key is given up ------------------------
claims = choosing([0, 0])
rc = claims.narrow_global_work("progress-report/Alpha")
check("narrowing takes the roadmap's key before it releases the bare one",
      rc == 0 and ST["calls"] == [("acquire", "progress-report/Alpha"), ("release", "progress")], ST["calls"])
check("…and the round then holds, heartbeats and exports the roadmap's key alone",
      claims.held == ("progress-report/Alpha", "alice/tauceti-claims") and ST["heartbeat"] == ["progress-report/Alpha"]
      and os.environ.get("TAUCETI_CLAIM_HELD") == "progress-report/Alpha" and os.environ.get("TAUCETI_CLAIM_KEY") == "progress-report/Alpha"
      and locally_held("progress-report/Alpha") and not locally_held("progress"))
claims.release()
check("release gives the roadmap's key back", ST["calls"][-1] == ("release", "progress-report/Alpha")
      and not locally_held("progress-report/Alpha") and "TAUCETI_CLAIM_HELD" not in os.environ)

# ---- 2. another worker's lease holds the roadmap: the bare claim stays as it was -------------------
claims = choosing([1])
rc = claims.narrow_global_work("progress-report/Alpha")
check("a roadmap another worker holds is rc 1, and the bare claim is kept",
      rc == 1 and ST["calls"] == [("acquire", "progress-report/Alpha")] and claims.held == ("progress", "alice/tauceti-claims")
      and os.environ.get("TAUCETI_CLAIM_HELD") == "progress" and locally_held("progress")
      and not locally_held("progress-report/Alpha"), (rc, ST["calls"], claims.held))
claims.release()

# ---- 3. a sibling on this host holds the roadmap: no network at all ---------------------------------
sibling = lc.LocalLease.acquire("progress-report/Alpha", "worker-B")
claims = choosing([])
rc = claims.narrow_global_work("progress-report/Alpha")
check("a roadmap a sibling holds is rc 1 without a claim.sh call", rc == 1 and ST["calls"] == []
      and claims.held == ("progress", "alice/tauceti-claims"), (rc, ST["calls"]))
claims.release()
sibling.release()

# ---- 4. the lease cannot be registered: still an exchange, on the local lock ------------------------
claims = choosing([2, 0])
rc = claims.narrow_global_work("progress-report/Alpha")
check("an unregistered lease still exchanges the claims, locally",
      rc == 2 and ("release", "progress") in ST["calls"] and claims.held is None and locally_held("progress-report/Alpha")
      and not locally_held("progress") and os.environ.get("TAUCETI_CLAIM_HELD") == "progress-report/Alpha", (rc, ST["calls"]))
claims.release()

# ---- 5. live_under and `claim.sh list --full <prefix>`, on a real namespace -------------------------
remote = TMP / "remote.git"
subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
env = {**os.environ, "CLAIM_REPO": "alice/tauceti-claims", "CLAIM_GITDIR_BASE": str(TMP / "scratch"),
       "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.file://{remote}.insteadOf",
       "GIT_CONFIG_VALUE_0": "https://github.com/alice/tauceti-claims", "TAUCETI_WORKER_ID": "worker-B"}
CLAIM_SH = str(REPO / "scripts" / "claim.sh")
for key, ttl in (("progress", 600), ("progress-report/Alpha", 600), ("progress-report/Beta", -5), ("progress-reports/Gamma", 600),
                 ("branch/7", 600)):
    p = subprocess.run([CLAIM_SH, "acquire", key, str(ttl)], env=env, capture_output=True, text=True)
    assert p.returncode == 0, (key, p.stderr)
p = subprocess.run([CLAIM_SH, "list", "--full", "progress-report"], env=env, capture_output=True, text=True)
check("`list --full progress-report` prints the leases under progress-report/ and no other",
      sorted(line.split("\t")[0] for line in p.stdout.splitlines()) == ["progress-report/Alpha", "progress-report/Beta"], p.stdout + p.stderr)
p = subprocess.run([CLAIM_SH, "list"], env=env, capture_output=True, text=True)
p2 = subprocess.run([CLAIM_SH, "acquire", "progress/Alpha", "600"], env=env, capture_output=True, text=True)
check("a key under the bare `progress` key cannot exist beside it, which is why the prefix differs", p2.returncode != 0)
check("`list` without a prefix still prints every key", len(p.stdout.splitlines()) == 5, p.stdout + p.stderr)
p = subprocess.run([CLAIM_SH, "list", "../x"], env=env, capture_output=True, text=True)
check("a prefix that is no claim key is refused", p.returncode == 2 and not p.stdout, (p.returncode, p.stdout))

os.environ.update({k: env[k] for k in ("CLAIM_GITDIR_BASE", "GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0")})
claims = tc.round.Claims(cfg, ctx)
check("live_under names the roadmaps with an unexpired lease", claims.live_under("progress-report") == {"Alpha"},
      claims.live_under("progress-report"))
check("held_elsewhere: another worker's unexpired lease, and neither an expired, an absent nor this worker's own",
      claims.held_elsewhere("progress") and not claims.held_elsewhere("progress-report/Beta")
      and not claims.held_elsewhere("progress-choose")
      and not tc.round.Claims(types.SimpleNamespace(wid="worker-B"), ctx).held_elsewhere("progress"))
tc.round.claims_repo = lambda: "alice/unreachable"
os.environ["GIT_CONFIG_KEY_0"] = f"url.file://{TMP}/absent.git.insteadOf"
os.environ["GIT_CONFIG_VALUE_0"] = "https://github.com/alice/unreachable"
check("…and a namespace that cannot be read holds nothing elsewhere", not claims.held_elsewhere("progress"))
check("…and none at all for a namespace with no lease under the prefix or that cannot be listed",
      claims.live_under("progress-report") in (set(), None), claims.live_under("progress-report"))

print(f"\n{'PASS' if not fails else 'FAIL'}: {fails} failure(s)")
sys.exit(1 if fails else 0)
