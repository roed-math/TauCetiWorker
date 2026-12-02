"""tauceti_worker.round — round lifecycle: the per-worker lock, signal/cleanup handling, the
branch-claim heartbeat, and the loop→child round spawn with process-group teardown."""

from __future__ import annotations

import atexit
import fcntl
import json
import os
import signal
import subprocess
import sys
import time

from . import gate as gate_mod
from .config import Config, Die, log
from .constants import CLAIM_HEARTBEAT_S, CLAIM_TTL_S, ROUND_TIMEOUT
from .github import claims_repo
from .local_claims import LocalLease, holder
from .paths import CLAIM_SH, self_argv, self_env

# ============================================================================
# Round lifecycle — flock (one round per worker), signal handling, cleanup, and
# the loop→child spawn with process-group teardown.
#
# Python's default close_fds=True means children never inherit the round.lock fd,
# so the old shell worker's hand-managed `9>&-` fd-leak fix (commit 3e4828b) is automatic; we
# also mark the lock fd non-inheritable as belt-and-suspenders. Running each round
# as a child of the loop in its OWN session is what makes timeout teardown, the
# cleanup-on-exit, and a SIGKILL-self-cleaning bubble behave like the shell.
# ============================================================================


class RoundContext:
    """Holds the per-worker round lock for the life of a round, runs cleanup on any exit, and routes
    SIGTERM→143 / SIGINT→130 through that cleanup (so a loop-sent SIGTERM still releases the lease)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._fd: int | None = None
        self._cleanups: list = []
        self._done = False

    def __enter__(self) -> RoundContext:
        self.cfg.state.mkdir(parents=True, exist_ok=True)
        path = self.cfg.state / "round.lock"
        fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o644)
        os.set_inheritable(fd, False)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise Die(
                f"another round for worker '{self.cfg.wid}' holds {path} — one round per worker at a time"
            ) from None
        self._fd = fd
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
        signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
        atexit.register(self._cleanup)
        # Register first: LIFO cleanup records resources after claim/build teardown.
        try:
            from .resources import RoundResources

            monitor = RoundResources(self.cfg).start()
            self.add_cleanup(monitor.finish)
        except Exception as error:
            log(f"resources: could not start sampling ({type(error).__name__}: {error})")
        return self

    def add_cleanup(self, fn) -> None:
        self._cleanups.append(fn)

    def _cleanup(self) -> None:
        if self._done:
            return
        self._done = True
        for fn in reversed(self._cleanups):  # LIFO: stop heartbeat, pop bubble, release claim
            try:
                fn()
            except Exception as e:
                log(f"cleanup step failed: {e}")
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def __exit__(self, *exc) -> bool:
        self._cleanup()
        return False


def spawn_round(argv_tail: list[str]) -> subprocess.Popen:
    """Spawn one round as a child in its OWN session (so the loop can kill the whole group). Invokes
    the current interpreter directly on this file (NOT via the uv shebang) to avoid a uv wrapper
    process between the loop and the round — sys.executable is already the uv-resolved interpreter."""
    cmd = self_argv("_round", *argv_tail)
    return subprocess.Popen(cmd, start_new_session=True, env=self_env())


def signal_group(pgid: int, sig: int) -> str:
    """Send `sig` to process group `pgid`. Returns "sent", "gone", or "denied"; never raises.

    "gone" is ESRCH: no such process group, so there is nothing to clean up.

    "denied" is EPERM: the group exists but killpg found no member it could signal. On Darwin that
    is what a group reports once its survivors are all zombies — XNU's killpg1 skips SZOMB members
    while iterating an explicit process group and then returns EPERM having signalled none — which
    is the state a just-killed leader is in until its parent wait()s it, and is why the round sweep
    blew up on macOS. It is NOT only that. A live member whose real or saved uid no longer matches
    ours (an agent running `sudo -u other`), a MAC policy denial, or the accepted pgid-reuse race
    landing on somebody else's group all report the same thing, and killpg cannot tell them apart.

    So "denied" must not be read as "clean". Callers stop, because a signal that could not be
    delivered will not be delivered by repeating it, but they say so rather than claiming success.
    """
    try:
        os.killpg(pgid, sig)
        return "sent"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "denied"


def kill_round_group(p: subprocess.Popen, term_grace: int = 30) -> None:
    """SIGTERM the round's process group, give it term_grace to clean up, then SIGKILL — the
    `timeout --kill-after=30s` teardown, but reaching the whole group (agent + build daemons)."""
    try:
        pgid = os.getpgid(p.pid)
    except ProcessLookupError:
        return
    sent = signal_group(pgid, signal.SIGTERM)
    if sent == "gone":
        return
    if sent == "denied":
        # Nothing in the group can be signalled, so neither the grace wait nor SIGKILL will achieve
        # anything, and p.wait() below would block for as long as the leader happens to live.
        log(f"WARNING: round group {pgid} refused SIGTERM; leaving teardown to the operator")
        return
    try:
        p.wait(term_grace)
    except subprocess.TimeoutExpired:
        if signal_group(pgid, signal.SIGKILL) == "denied" and p.poll() is None:
            # The leader is still running and we could not signal its group. Nothing here can force
            # it down, and p.wait() below would block forever, so report and leave it to the operator.
            log(f"WARNING: round {p.pid} is still alive but its process group refused SIGKILL; not waiting")
            return
        p.wait()


def reap_round_group(pgid: int, term_grace: float = 2.0) -> None:
    """Sweep any processes still alive in a finished round's process group — the background poll-loops a
    tool-using agent leaves behind. Claude Code's Bash tool, waiting on a backgrounded `lake build`,
    synthesizes `until ... do sleep; done` (and, on a job-control quirk in non-interactive bash, a
    `until ! kill -0 %1; do :; done` that busy-spins a whole core). When the agent exits 0 those loops
    have no parent left and reparent to init, surviving forever. The round runs in its OWN session
    (spawn_round's start_new_session ⇒ the group id equals the leader pid), so signalling `pgid` reaches
    only the round's descendants — never the loop driver or the user's shell. Idempotent: a no-op when
    the group is already empty (the clean, common case) or already torn down by kill_round_group."""
    sent = signal_group(pgid, signal.SIGTERM)
    if sent == "gone":
        return  # group empty — round left nothing behind
    if sent == "denied":
        log(f"round group {pgid}: nothing signalable left to sweep (likely already-exited stragglers)")
        return
    deadline = time.monotonic() + term_grace
    while time.monotonic() < deadline:
        probe = signal_group(pgid, 0)
        if probe == "gone":
            return  # stragglers died on SIGTERM
        if probe == "denied":
            log(f"round group {pgid}: survivors are no longer signalable; leaving them")
            return
        time.sleep(0.05)
    if signal_group(pgid, signal.SIGKILL) == "denied":
        log(f"WARNING: round group {pgid} ignored SIGTERM and refused SIGKILL; stragglers may survive")


def run_claim_sh(args: list[str], claim_repo: str) -> int:
    """Run `claim.sh <args>` against `claim_repo` and return its verdict (see scripts/claim.sh: acquire
    is 0 mine, 1 held by another worker, 2 could not be registered). One seam, so a test can script
    the verdicts without a git remote.

    Every subcommand is admitted by the fleet gate first — the lease writers (acquire/renew/release/gc)
    as a `git_push` to the claim namespace, the rest as a `git_read` — and recorded after. The
    admission token travels to claim.sh in its environment so the script does not admit a second time.
    A refusal is rc 2 with `gate: refused (<reason>)` logged: to every caller that is "could not be
    registered", the same cooperative fail-open as a push the namespace rejected."""
    gate = gate_mod.current()
    kind, op = gate_mod.classify_claim(args)
    try:
        adm = gate.admit(op, claim_repo, kind)
    except gate_mod.GateRefused as e:
        log(f"claim {op}: {e.message()}")
        return 2
    env = {**os.environ, "CLAIM_REPO": claim_repo, **adm.child_env()}
    t0 = time.monotonic()
    p = subprocess.run([CLAIM_SH, *args], capture_output=True, env=env, text=True)
    # 1 is a verdict (held by another / lost), not a failure of the transport.
    gate.record(
        adm,
        gate_mod.Outcome.from_process(p, ok=p.returncode in (0, 1), duration_ms=int((time.monotonic() - t0) * 1000)),
    )
    return p.returncode


class Claims:
    """[COOP] branch claims + the [HARD] push-arbiter env. Mutating tasks take a branch/<pr> claim and
    heartbeat it (dedup only; git-safe-push's branch CAS is the real guarantee); roadmap rounds take an
    author/<area>/<slug> claim and progress rounds `progress-choose` while they choose a roadmap and
    `progress-report/<roadmap>` while they write, through the same layers. The heartbeat is a
    detached child that dies with the parent via an inherited pipe (EOF when the parent goes, even on
    SIGKILL), never runs the round's cleanup, and never holds the round.lock fd (pass_fds keeps only
    the pipe; the lock fd is non-inheritable + closed by close_fds).

    Every claim is taken in two layers, local first. The host-local flock (local_claims) is consulted
    before any network call: a key a sibling worker on this host holds is skipped for free, and only a
    key that is locally ours goes on to the GitHub lease that peers on other hosts can see. The local
    lock is kept for as long as the GitHub lease would be — including when the GitHub claim cannot be
    registered at all (rc 2), so same-host dedup works with no writable claim repo — and released
    wherever the GitHub lease is."""

    def __init__(self, cfg: Config, ctx: RoundContext):
        self.cfg = cfg
        self.ctx = ctx
        self.held: tuple[str, str] | None = None
        self.local: LocalLease | None = None
        self._hb: subprocess.Popen | None = None
        self._hb_wfd: int | None = None

    def _owner(self) -> str:
        return getattr(self.cfg, "wid", None) or os.environ.get("TAUCETI_WORKER_ID") or f"pid-{os.getpid()}"

    def _take_local(self, key: str, what: str) -> bool:
        """The local layer: True when `key` is now locked by this round. A Claims holds one local lock
        at a time, so any earlier one (a candidate this round moved on from) is dropped first."""
        self._drop_local()
        lease = LocalLease.acquire(key, self._owner())
        if lease is None:
            who = holder(key)
            log(f"{what} held by a sibling on this host{f' ({who})' if who else ''} — skipping (no network)")
            return False
        self.local = lease
        return True

    def _drop_local(self) -> None:
        if self.local is not None:
            self.local.release()
            self.local = None
        os.environ.pop("TAUCETI_CLAIM_HELD", None)

    def _keep(self, key: str, claim_repo: str, rc: int, what: str) -> None:
        """The key is this round's, either as a live GitHub lease (rc 0) or locally only (rc 2, the lease
        could not be registered). Either way the agent's own `claim.sh acquire <key>` has nothing left
        to do, so TAUCETI_CLAIM_HELD lets claim.sh answer it without a push."""
        os.environ["TAUCETI_CLAIM_SH"] = CLAIM_SH
        os.environ["TAUCETI_CLAIM_HELD"] = key
        self.ctx.add_cleanup(self.release)
        if rc == 0:
            self.held = (key, claim_repo)
            # TAUCETI_CLAIM_REPO names the lease git-safe-push renews before pushing. An agent-invoked
            # claim.sh reads $CLAIM_REPO instead, which do_roadmap points at this same namespace.
            os.environ["TAUCETI_CLAIM_REPO"] = claim_repo
            os.environ["TAUCETI_CLAIM_KEY"] = key
            self.start_heartbeat(key, claim_repo)
        else:
            log(
                f"claim acquire {what} errored (rc={rc}) against {claim_repo} — proceeding unclaimed "
                f"(branch CAS still protects; same-host dedup still holds through the local lock). If this "
                f"repeats, this account cannot push there; set CLAIM_REPO=<a repo your whole fleet can push "
                f"to> to pick the namespace yourself."
            )
            os.environ.pop("TAUCETI_CLAIM_KEY", None)
            os.environ.pop("TAUCETI_CLAIM_REPO", None)

    def begin_branch_work(self, pr: int, head: str, refname: str, owner: str, repo: str) -> bool:
        """Take the branch claim and set the push-arbiter env. Returns False if claimed elsewhere
        (caller skips this PR — dedup). A claim error is non-fatal: proceed unclaimed (CAS still protects).

        The claim goes to the worker's claim namespace, NOT to the PR's head repository: `branch/<pr>`
        is keyed on the canonical PR number, so two workers contend for it wherever they are, whereas a
        claim in someone else's fork is one only its owner can push. `owner`/`repo` still name the head
        repo, because that is where the push arbiter's branch CAS runs."""
        key = f"branch/{pr}"
        if not self._take_local(key, f"branch #{pr}"):
            return False
        claim_repo = claims_repo()
        rc = run_claim_sh(["acquire", key, str(CLAIM_TTL_S)], claim_repo)
        if rc == 1:
            self._drop_local()
            log(f"branch #{pr} claimed by another worker — skipping (COOP dedup)")
            return False
        os.environ["TAUCETI_PUSH_REF"] = refname
        os.environ["TAUCETI_PUSH_EXPECT"] = head
        os.environ["TAUCETI_PUSH_REMOTE"] = f"https://github.com/{owner}/{repo}"
        self._keep(key, claim_repo, rc, f"#{pr}")
        return True

    def begin_target_work(self, area: str, slug: str) -> int:
        """Take the authoring claim `author/<area>/<slug>` for one operator-list target BEFORE the agent
        launches, so workers sharing a target list settle who does what without the agents racing.
        Returns claim.sh's verdict: 0 = ours (lease held, heartbeat running, released on cleanup, and
        the push-arbiter env set so git-safe-push fails closed if the lease is lost); 1 = another worker
        holds it (the caller moves to its next candidate); 2 = the claim could not be registered (the
        caller proceeds unclaimed — the same cooperative fail-open as begin_branch_work). The agent's
        own `claim.sh acquire` of the same key later returns 0 without a push: the key is exported as
        TAUCETI_CLAIM_HELD on both 0 and 2, since the worker chose the target either way.

        A key a sibling worker on this host already holds is reported as 1 without any network call."""
        return self._begin(f"author/{area}/{slug}", f"target {area}/{slug}")

    def begin_global_work(self, key: str) -> int:
        """Take a claim on a bare key that is not a branch or a target — `progress-choose`, whose decision
        (which roadmap is busiest) is global, so two workers must not be choosing at the same moment.
        Same two layers and the same verdicts as begin_target_work: 0 = ours (local lock, GitHub lease,
        heartbeat, released on cleanup, TAUCETI_CLAIM_HELD exported), 1 = held elsewhere (a sibling on
        this host costs no network call), 2 = could not be registered (local lock kept, proceed
        unclaimed). It sets none of the push-arbiter env: there is no branch for git-safe-push to
        arbitrate."""
        return self._begin(key, key)

    def narrow_global_work(self, key: str) -> int:
        """Exchange the claim this round holds for `key`, taking `key` before the old one is given up,
        so no moment exists at which this round holds neither. The verdicts are begin_global_work's: on
        1 (held elsewhere) the old claim is kept as it was; on 0 or 2 the old one is released and `key`
        is this round's.

        For progress rounds: the claim on `progress-choose` covers only the choice of a roadmap, and the round
        then narrows to `progress-report/<roadmap>` for the writing, so that the next worker can choose while
        this one writes."""
        lease = LocalLease.acquire(key, self._owner())
        if lease is None:
            who = holder(key)
            log(f"{key} held by a sibling on this host{f' ({who})' if who else ''} — skipping (no network)")
            return 1
        claim_repo = claims_repo()
        rc = run_claim_sh(["acquire", key, str(CLAIM_TTL_S)], claim_repo)
        if rc == 1:
            lease.release()
            return 1
        self.stop_heartbeat()
        self.release()
        self.local = lease
        self._keep(key, claim_repo, rc, key)
        return rc

    def live_under(self, prefix: str) -> set[str] | None:
        """The keys under `prefix/` that some worker holds an unexpired lease on, without the prefix; None
        when the namespace could not be read. This round's own lease is among them."""
        claim_repo = claims_repo()
        gate = gate_mod.current()
        try:
            adm = gate.admit("list", claim_repo, gate_mod.GIT_READ)
        except gate_mod.GateRefused as e:
            log(f"claim list: {e.message()}")
            return None
        p = subprocess.run(
            [CLAIM_SH, "list", "--full", prefix], capture_output=True, text=True,
            env={**os.environ, "CLAIM_REPO": claim_repo, **adm.child_env()},
        )
        gate.record(adm, gate_mod.Outcome.from_process(p))
        if p.returncode != 0:
            return None
        live, now = set(), time.time()
        for line in p.stdout.splitlines():
            key, _, lease = line.partition("\t")
            try:
                expires = json.loads(lease).get("expires_at")
            except (ValueError, AttributeError):
                continue
            if isinstance(expires, int | float) and expires > now and key.startswith(prefix + "/"):
                live.add(key[len(prefix) + 1:])
        return live

    def held_elsewhere(self, key: str) -> bool:
        """Whether another worker holds an unexpired lease on `key`. False when it could not be read."""
        claim_repo = claims_repo()
        gate = gate_mod.current()
        try:
            adm = gate.admit("read", claim_repo, gate_mod.GIT_READ)
        except gate_mod.GateRefused as e:
            log(f"claim read: {e.message()}")
            return False
        p = subprocess.run(
            [CLAIM_SH, "read", key], capture_output=True, text=True,
            env={**os.environ, "CLAIM_REPO": claim_repo, **adm.child_env()},
        )
        gate.record(adm, gate_mod.Outcome.from_process(p))
        try:
            lease = json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else {}
            expires = lease.get("expires_at")
        except (ValueError, AttributeError):
            return False
        return isinstance(expires, int | float) and expires > time.time() and lease.get("owner") != self._owner()

    def _begin(self, key: str, what: str) -> int:
        if not self._take_local(key, what):
            return 1
        claim_repo = claims_repo()
        rc = run_claim_sh(["acquire", key, str(CLAIM_TTL_S)], claim_repo)
        if rc == 1:
            self._drop_local()
            return 1
        self._keep(key, claim_repo, rc, what)
        return rc

    def start_heartbeat(self, key: str, claim_repo: str) -> None:
        rfd, wfd = os.pipe()
        os.set_inheritable(rfd, True)
        cmd = self_argv("_heartbeat", key, "--ppipe", str(rfd))
        env = self_env(
            {
                **os.environ,
                "CLAIM_REPO": claim_repo,
                "TAUCETI_CLAIM_SH": CLAIM_SH,
                "CLAIM_TTL": str(CLAIM_TTL_S),
            }
        )
        self._hb = subprocess.Popen(cmd, pass_fds=[rfd], env=env)
        os.close(rfd)  # parent keeps only the write end; its closure (or death) is the EOF signal
        self._hb_wfd = wfd
        self.ctx.add_cleanup(self.stop_heartbeat)

    def stop_heartbeat(self) -> None:
        if self._hb_wfd is not None:
            try:
                os.close(self._hb_wfd)  # EOF → the heartbeat child exits on its own
            except OSError:
                pass
            self._hb_wfd = None
        if self._hb is not None:
            try:
                self._hb.terminate()
                self._hb.wait(5)
            except Exception:
                pass
            self._hb = None

    def release(self) -> None:
        """Give the claim back: the GitHub lease (one push) if one was registered, then the local lock."""
        if self.held:
            key, claim_repo = self.held
            run_claim_sh(["release", key], claim_repo)  # through the gate: a halted fleet releases nothing
            self.held = None
            os.environ.pop("TAUCETI_CLAIM_KEY", None)
            os.environ.pop("TAUCETI_CLAIM_REPO", None)
        self._drop_local()


def cmd_heartbeat(args) -> int:
    """Internal: renew a claim lease every CLAIM_HEARTBEAT_S until the parent dies (pipe EOF) or the
    lease is lost. Never runs the round's cleanup (default signal disposition, no RoundContext)."""
    import select

    key = args.key
    ppipe = args.ppipe
    while True:
        if ppipe is not None:
            r, _, _ = select.select([ppipe], [], [], CLAIM_HEARTBEAT_S)
            if r:  # readable ⇒ EOF (we never write to the pipe) ⇒ parent gone
                try:
                    if os.read(ppipe, 1) == b"":
                        return 0
                except OSError:
                    return 0
        else:
            time.sleep(CLAIM_HEARTBEAT_S)
        # Through the gate like every other push: during a cooldown or a halt the renewal is refused
        # (rc 2) and the lease is simply allowed to expire, which is the design's intent.
        if run_claim_sh(["renew", key], os.environ.get("CLAIM_REPO", "")) != 0:
            return 0  # lease lost → stop renewing so it can expire


def run_round_subprocess(argv_tail: list[str], timeout: int = ROUND_TIMEOUT) -> int:
    """Run one round as a child under a hard timeout; tear down the group on expiry. Used by the loop.
    Maps a timed-out round to rc 124, a SIGKILL-after-grace to 137 (matching the shell's `timeout`)."""
    p = spawn_round(argv_tail)
    pgid = p.pid  # spawn_round's start_new_session ⇒ the round leads its own group; pgid == leader pid
    try:
        return p.wait(timeout)
    except subprocess.TimeoutExpired:
        log(f"round timed out after {timeout}s — tearing down")
        kill_round_group(p)
        rc = p.returncode
        return 137 if rc is not None and rc < 0 and -rc == signal.SIGKILL else 124
    except KeyboardInterrupt:
        kill_round_group(p)
        raise
    finally:
        # Even a round that exits 0 can leave the agent's backgrounded build-waiters alive; the timeout
        # path's kill_round_group never runs for it. Sweep the group on EVERY exit so a leaked poll-loop
        # lives at most one round, not forever (a no-op once kill_round_group already cleared the group).
        # Unlike kill_round_group (which signals while the leader PID is still live), p.wait() has already
        # reaped the leader here, so the group is held open only by stragglers. The lone wrong-kill window
        # — the freed leader PID being reused AND the reuser making itself a group leader before this line
        # — is microseconds wide and needs a deliberate setsid; we accept it. (One-shot `tauceti work`
        # runs the round in-process, not through here, so it is not swept; only the unbounded --loop leak
        # is operationally damaging, so that scope gap is acceptable.)
        reap_round_group(pgid)
