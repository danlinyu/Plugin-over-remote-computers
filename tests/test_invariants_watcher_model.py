"""Exhaustive bounded model check of the mount watcher (`reconcile_mounts_once`).

The REAL `reconcile_mounts_once` (and the real `unmount_machine_mounts`, daemon-record handling, mount lock
and registry code underneath it) is driven against the simulated world in `tests/_simworld.py`. Between
ticks an adversarial environment picks ONE event from a small alphabet; every event sequence up to the stated
depth is explored breadth-first with state hashing, every safety invariant is checked on every tick, and
three liveness "closures" (environment frozen benign / everything down / unchanged) run until the watcher's
state repeats - from every distinct state reached, or from the states at the final depth for the three
widest alphabets (see CONFIGS). Run with REMOTE_FLEET_MODEL_STATS=1 to print the state/transition counts.

"Proved" below always means: exhaustively checked for every event sequence of length <= depth over the listed
alphabet from the listed start states. Nothing here contacts a real host, mount, daemon or cache.

Event alphabet (each event is followed by exactly one watcher tick)
    tick            nothing changes; 4 s later (1.2 s after a `needs_fast_recheck` tick)
    flip:<id>       the machine's sshd starts / stops answering
    vpn             the campus VPN tunnel connects / disconnects
    mode:<m>        outcome of mount attempts from now on: ok | fail | partial (first drive only) |
                    perm (permission_denied) | ok_ts (succeeds, but lands on the Tailscale address)
    unmount:<id>    user unmounts by hand: mounts AND daemon records vanish
    eject:<id>      user ejects in Finder: mounts vanish, daemons and their records stay
    ejectone:<id>   user ejects only the last drive
    handmount:<id>  user mounts by hand (only while the machine is reachable)
    die:<id>        the primary drive's rclone daemon dies
    stale:<id>      the machine's mounts stop answering (health probe turns unhealthy until re-mounted)
    lock            another process takes / releases `mount-all.lock`
    wedge           force-unmounts start / stop failing
    wake            wake-from-sleep tick (`force_health_check=True`)
    t60, t700       60 s / 700 s pass before the next tick

Invariants (ids as reported by `_simworld.Monitor` / `_simworld.closure`)
    I0  no real subprocess / socket / signal is ever used
    I1  a daemon is never killed while its mount is still attached
    I2  the container dir `<root>/<id>` is never removed, replaced or mounted over; its Spotlight marker and
        its `container_only` registry entry survive; the directory of a still-mounted drive is never removed
    I3  offline detach only after 3 consecutive missed probes - and then on that very tick if the lock is free
    I4  no mount attempt before the promised retry time; the promised delay stays within [15 s, 600 s] and
        never shrinks until a success; at most one attempt per machine per tick; at most 3 partial follow-ups
    I5  unreachable and unmounted => zero mount attempts, unmounts, daemon kills, health probes and actions
    I6  every mount / unmount / daemon kill / cache cleanup happens while THIS process holds
        `mount-all.lock`; while another process holds it a tick changes nothing on disk or in the mount table
    I7a VPN host: never probed, resolved or mounted while the VPN is down and it is unmounted
    I7b VPN host: never port-probed while mounted with the VPN up (except wake ticks / after a missed probe);
        any machine: `resolve_endpoint` (a real probe) only together with a mount attempt
    I7c VPN host: after a manual unmount, never re-mounted during the same VPN session
    I7d `opt_in_only` host: never auto-mounted
    I7e a mounted VPN host is probed once the VPN is down; an ordinary machine is probed on every tick
    I9  a tick never raises; the result always has bool `ok`, list `actions`, bool `needs_fast_recheck`
    I10 `needs_fast_recheck` is True exactly when a mounted machine has missed fewer than 3 probes, or has
        missed 3+ and the lock blocked the detach
    I11 steady state (mounted, answering, daemons alive, nothing pending) is silent: no health probe, no
        mount, no unmount, no action
    I13 a tick sleeps at most one reconnect-settle (2.5 s) per machine
    L1  benign closure: every machine that may be auto-mounted ends up stably mounted, within 660 s
    L2  down closure: everything is detached within 3 ticks, no daemon records remain, then silence
    L3  no endless unmount/remount cycle without an environment change
    L4  no endless mount attempts faster than the 15 s minimum backoff
    L5  no endless health probing in steady state
    L6  a mount the watcher itself found unhealthy is eventually repaired
    L7  drives that failed at connect time are eventually mounted once the environment is benign
    L8  a machine that stays unreachable is eventually detached (documented exception D1: a VPN host whose
        tunnel stays up is not probed, see `test_documented_blind_spot_...`)
    L9  no daemon is left running forever for a drive that is no longer mounted

Known counterexamples found by this search are excluded by `classify` (exactly those, by observable context)
and each is pinned as its own `expectedFailure` test in `WatcherCounterexampleTests`.
"""

from __future__ import annotations

from contextlib import contextmanager
import os
import sys
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import _simworld as S  # noqa: E402
from remote_fleet import mac_integration as mi  # noqa: E402


# --------------------------------------------------------------------------------------------------------
# Known counterexamples (see WatcherCounterexampleTests for the minimal trace of each)
# --------------------------------------------------------------------------------------------------------
KNOWN: Dict[str, str] = {
    # W1-W11 were counterexamples found by this search on 2026-11-30; all are fixed and pinned as regression
    # tests in `WatcherRegressionTests`. The only remaining exclusion is a deliberate design decision:
    "D1": "by design: a VPN host that dies while the tunnel stays up is not noticed until a wake tick",
}


def classify(v: S.Violation) -> Optional[str]:
    """Map a violation to a documented exception (None = a real violation, which fails the test)."""
    c = v.ctx
    if v.inv == "L8" and c.get("opt_in") and c.get("vpn_up"):
        return "D1"
    return None


@contextmanager
def world(*makers: Any, **kw: Any) -> Iterator[S.SimWorld]:
    with tempfile.TemporaryDirectory() as tmp:
        with S.SimWorld(tmp, [mk() for mk in makers], **kw) as w:
            yield w


def vault() -> Tuple[Any, List[str]]:
    return S.make_hawk(opt_in_only=True, machine_id="vault")


def start_states(w: S.SimWorld, premount: Sequence[str]) -> Dict[str, S.Snap]:
    """A freshly started watcher (its first tick is always a forced health check) facing: nothing mounted;
    each machine already mounted by an earlier run; a VPN host already mounted with the tunnel up."""
    base = w.snapshot()
    roots = {"fresh": base}
    for mid in premount:
        w.restore(base)
        w.premount(mid)
        roots[f"premounted:{mid}"] = w.snapshot()
        if w.machine[mid].is_opt_in_mount():
            w.restore(base)
            w.premount(mid)
            w.vpn = True
            roots[f"premounted+vpn:{mid}"] = w.snapshot()
    w.restore(base)
    return roots


def run(w: S.SimWorld, events: Sequence[str]) -> List[Tuple[str, Optional[Dict[str, Any]], List[S.Violation], List[Any]]]:
    out = []
    for ev in events:
        assert w.enabled(ev), f"scripted event {ev!r} is not enabled here"
        res, viol = w.step(ev)
        out.append((ev, res, viol, list(w.fx)))
    return out


def fx_of(steps: Sequence[Tuple[Any, ...]], kind: str, mid: str) -> List[Any]:
    return [e for _ev, _res, _viol, fx in steps for e in fx if e[0] == kind and e[1] == mid]


# (machines, alphabet, depth, machines that may already be mounted when the watcher starts, options)
# Liveness closures run from EVERY distinct state reached, except where `"liveness": "leaves"` limits them
# to the states at the final depth (the wide alphabets, to stay inside the time budget).
CONFIGS: Dict[str, Tuple[Tuple[Any, ...], List[str], int, List[str], Dict[str, Any]]] = {
    "lan_windows_pc": (
        (S.make_pc,),
        ["tick", "flip:pc", "mode:fail", "mode:ok", "mode:partial", "unmount:pc", "eject:pc", "die:pc", "lock",
         "t60", "t700"],
        6, ["pc"], {"liveness": "leaves"},
    ),
    "lan_windows_pc_deep": (
        (S.make_pc,),
        ["tick", "flip:pc", "mode:fail", "mode:ok", "eject:pc", "die:pc", "lock", "wake", "stale:pc"],
        10, ["pc"], {},
    ),
    "lan_windows_pc_wedged_or_tailscale": (
        (S.make_pc,),
        ["tick", "flip:pc", "mode:fail", "mode:ok", "mode:ok_ts", "mode:perm", "die:pc", "wedge", "wake",
         "stale:pc", "ejectone:pc", "handmount:pc", "unmount:pc", "t60"],
        4, ["pc"], {},
    ),
    "vpn_slurm_host": (
        (S.make_hawk,),
        ["tick", "vpn", "flip:hawk", "mode:fail", "mode:ok", "unmount:hawk", "eject:hawk", "die:hawk", "lock",
         "wake", "stale:hawk", "t60", "t700", "handmount:hawk"],
        6, ["hawk"], {"liveness": "leaves"},
    ),
    "vpn_slurm_host_deep": (
        (S.make_hawk,),
        ["tick", "vpn", "mode:fail", "mode:ok", "unmount:hawk", "eject:hawk", "lock"],
        10, ["hawk"], {},
    ),
    "opt_in_only_host": (
        (vault,),
        ["tick", "vpn", "flip:vault", "mode:fail", "mode:ok", "unmount:vault", "eject:vault", "die:vault", "lock",
         "wake", "stale:vault", "t60", "handmount:vault"],
        5, ["vault"], {},
    ),
    "lan_linux_host_unicode_root": (
        (S.make_spark,),
        ["tick", "flip:spark01", "mode:fail", "mode:ok", "mode:perm", "unmount:spark01", "eject:spark01",
         "die:spark01", "lock", "wake", "stale:spark01", "t60", "t700"],
        5, ["spark01"], {"root_name": "Ext\u00e9rnal SSD (2)/Remote Comput\u00e9rs", "nfd_table": True},
    ),
    "pc_and_vpn_host_together": (
        (S.make_pc, S.make_hawk),
        ["tick", "flip:pc", "vpn", "mode:fail", "mode:ok", "unmount:hawk", "eject:pc", "lock", "t60"],
        4, ["pc", "hawk"], {"liveness": "leaves"},
    ),
}

_STATS: Dict[str, str] = {}


class WatcherModelCheckTests(unittest.TestCase):
    """One exhaustive exploration per configuration; any violation that is not a pinned counterexample fails."""

    def _check(self, name: str) -> S.Report:
        makers, alphabet, depth, premount, opts = CONFIGS[name]
        opts = dict(opts)
        opts_live = opts.pop("liveness", True)
        with world(*makers, **opts) as w:
            rep = S.explore(w, start_states(w, premount), alphabet, depth, known=classify,
                            liveness=opts_live)
        _STATS[name] = f"depth {depth}, {len(alphabet)} events: {rep.summary()}; known hits {sorted(rep.known_hits())}"
        if os.environ.get("REMOTE_FLEET_MODEL_STATS"):
            sys.stderr.write(f"\n[model] {name}: {_STATS[name]}\n")
            for label, f in sorted(rep.known_hits().items()):
                sys.stderr.write(f"[model]   {label} x{f.count}: root={f.root} trace={f.trace}\n")
        # the bound was really reached, with real work done at every level
        self.assertEqual(len(rep.per_depth), depth + 1)
        self.assertTrue(all(n > 0 for n in rep.per_depth), rep.per_depth)
        self.assertGreater(rep.transitions, 500)
        new = rep.unknown()
        self.assertEqual(
            new, [],
            f"{name}: {len(new)} NEW invariant violation(s) (shortest trace first):\n"
            + "\n".join(f"  {f!r}" for f in sorted(new, key=lambda f: len(f.trace))),
        )
        return rep

    def test_lan_windows_pc_all_sequences_to_depth_6(self) -> None:
        self._check("lan_windows_pc")

    def test_lan_windows_pc_core_events_with_wake_and_stale_mounts_to_depth_10(self) -> None:
        self._check("lan_windows_pc_deep")

    def test_lan_windows_pc_with_failing_unmounts_and_tailscale_landing_to_depth_4(self) -> None:
        self._check("lan_windows_pc_wedged_or_tailscale")

    def test_vpn_slurm_host_all_sequences_to_depth_6(self) -> None:
        self._check("vpn_slurm_host")

    def test_vpn_slurm_host_core_events_to_depth_10(self) -> None:
        self._check("vpn_slurm_host_deep")

    def test_opt_in_only_host_all_sequences_to_depth_5(self) -> None:
        self._check("opt_in_only_host")

    def test_lan_linux_host_under_a_unicode_root_with_nfd_mount_table_to_depth_5(self) -> None:
        self._check("lan_linux_host_unicode_root")

    def test_pc_and_vpn_host_together_to_depth_4(self) -> None:
        rep = self._check("pc_and_vpn_host_together")
        # nothing about one machine ever needed an exclusion that the single-machine runs did not need
        self.assertLessEqual(set(rep.known_hits()), set(KNOWN))


class CheckerSelfTests(unittest.TestCase):
    """The monitors are not vacuous: deliberately broken watchers are caught, and traces shrink."""

    ALPHABET = ["tick", "flip:pc", "eject:pc", "lock"]

    def _explore(self, w: S.SimWorld, depth: int = 3) -> S.Report:
        return S.explore(w, start_states(w, ["pc"]), self.ALPHABET, depth, known=classify, liveness=False)

    def test_unmutated_watcher_is_clean_on_the_self_test_alphabet(self) -> None:
        with world(S.make_pc) as w:
            self.assertEqual(self._explore(w).findings, {})

    def test_detaching_after_a_single_missed_probe_is_caught(self) -> None:
        with world(S.make_pc) as w:
            w.tick_kwargs["offline_fail_threshold"] = 1
            invs = {f.example.inv for f in self._explore(w).findings.values()}
        self.assertIn("I3", invs)
        self.assertIn("I10", invs)

    def test_ignoring_the_mount_lock_is_caught(self) -> None:
        @contextmanager
        def fake_lock(cache_dir: Any = None) -> Iterator[bool]:
            yield True

        with world(S.make_pc) as w, patch("remote_fleet.mac_integration._try_acquire_mount_lock", new=fake_lock):
            invs = {f.example.inv for f in self._explore(w).findings.values()}
        self.assertIn("I6", invs)

    def test_killing_daemons_before_unmounting_is_caught(self) -> None:
        real_unmount = mi.unmount_machine_mounts

        def kill_first(machine_id: str, container_dir: Any) -> Dict[str, Any]:
            for _stem, _mf, meta in mi._get_machine_daemon_metas(machine_id, container_dir):
                mi._safe_kill_rclone_daemon_pid(int(meta["pid"]))
            return real_unmount(machine_id, container_dir)

        with world(S.make_pc) as w, patch("remote_fleet.mac_integration.unmount_machine_mounts", new=kill_first):
            invs = {f.example.inv for f in self._explore(w).findings.values()}
        self.assertIn("I1", invs)

    def test_a_padded_failing_trace_shrinks_to_the_minimal_one(self) -> None:
        """Mutant: detach after a single missed probe (I3). The padded trace shrinks to one `flip`."""
        padded = ["tick", "lock", "lock", "wake", "tick", "flip:pc", "tick", "flip:pc", "tick"]

        def bad(steps: List[Tuple[str, Any, List[S.Violation]]]) -> bool:
            return any(v.inv == "I3" for _ev, _res, viol in steps for v in viol)

        def mutant(w: S.SimWorld) -> None:
            w.tick_kwargs["offline_fail_threshold"] = 1
            w.premount("pc")

        minimal = S.shrink(lambda: world(S.make_pc), mutant, padded, bad)
        self.assertEqual(minimal, ["flip:pc"], minimal)
        with world(S.make_pc) as w:
            mutant(w)
            self.assertTrue(bad(w.replay(minimal)))

    def test_snapshot_restore_round_trips_exactly(self) -> None:
        with world(S.make_pc, S.make_hawk) as w:
            run(w, ["tick", "vpn", "mode:fail", "die:pc", "eject:hawk"])
            before = w.snapshot()
            run(w, ["mode:ok", "flip:pc", "tick", "tick", "vpn", "t700"])
            self.assertNotEqual(w.snapshot().key, before.key)
            w.restore(before)
            w._scan_disk()
            after = w.snapshot()
            self.assertEqual(after.key, before.key)
            self.assertEqual((after.metas, after.children, after.registry), (before.metas, before.children, before.registry))


class WatcherScriptedBehaviourTests(unittest.TestCase):
    """Behaviour pinned by the exploration above, written out as plain traces (all pass on current code)."""

    def test_a_dead_gui_session_result_still_has_the_three_documented_keys(self) -> None:
        with world(S.make_pc, S.make_spark) as w:
            w.mode = "stale_session"
            res, viol = w.step("tick")
        self.assertEqual(viol, [])
        assert res is not None
        self.assertEqual((res["ok"], res["stale_session"], res["needs_fast_recheck"]), (False, True, False))
        self.assertIsInstance(res["actions"], list)

    def test_exactly_three_consecutive_misses_detach_and_one_answer_resets_the_count(self) -> None:
        with world(S.make_pc) as w:
            run(w, ["tick", "tick"])
            steps = run(w, ["flip:pc", "tick", "flip:pc", "flip:pc", "tick"])
            self.assertEqual(fx_of(steps, "unmount", "pc"), [], "two misses, an answer, two misses: no detach")
            self.assertEqual([s[1]["needs_fast_recheck"] for s in steps], [True, True, False, True, True])
            last = run(w, ["tick"])
            self.assertEqual(sorted(e[2] for e in fx_of(last, "unmount", "pc")), ["C", "D", "Y"])
            self.assertEqual(w.actions(last[0][1]), ["pc:detached_offline"])
            self.assertEqual([e[0] for e in last[0][3] if e[0] in ("unmount", "kill")], ["unmount"] * 3 + ["kill"] * 3)

    def test_documented_blind_spot_vpn_host_dying_while_the_tunnel_stays_up(self) -> None:
        """D1 (by design, see the comment in `reconcile_mounts_once`): while the VPN is up a mounted VPN host
        is not port-probed, so its death goes unnoticed until the next wake tick; then 3 misses detach it."""
        with world(S.make_hawk) as w:
            run(w, ["vpn", "tick"])
            self.assertEqual(w.mounted["hawk"], {"Home"})
            steps = run(w, ["flip:hawk"] + ["tick"] * 20 + ["t700"])
            self.assertEqual(fx_of(steps, "probe", "hawk"), [])
            self.assertEqual(w.mounted["hawk"], {"Home"})
            steps = run(w, ["wake", "tick", "tick"])
            self.assertEqual(len(fx_of(steps, "probe", "hawk")), 3)
            self.assertEqual(w.mounted["hawk"], set())

    def test_backoff_schedule_for_lan_and_vpn_hosts(self) -> None:
        def delays(maker: Any, mid: str, mode: str, vpn: bool) -> List[float]:
            with world(maker) as w:
                w.mode = mode
                w.vpn = vpn
                seen: List[float] = []
                for _ in range(400):
                    res, viol = w.run_tick(S.TICK_SEC, False)
                    self.assertEqual([v for v in viol if classify(v) is None], [])
                    seen += [a["retry_in_sec"] for a in res["actions"] if a["action"] == "mount_failed"]
                return seen

        self.assertEqual(delays(S.make_pc, "pc", "fail", False)[:7], [15.0, 30.0, 60.0, 120.0, 600.0, 600.0, 600.0][:7])
        self.assertEqual(delays(S.make_pc, "pc", "perm", False)[:2], [600.0, 600.0])
        self.assertEqual(delays(S.make_hawk, "hawk", "fail", True)[:3], [15.0, 600.0, 600.0])


class WatcherRegressionTests(unittest.TestCase):
    """Minimal counterexample traces the model checker found on 2026-11-30 (each docstring describes the
    original bug). All are fixed; each test states the invariant with plain assertions on what the simulated
    world observed, so any regression fails here with the shortest known trace."""

    def test_W1_finder_eject_of_vpn_host_while_mount_lock_is_busy_is_remounted(self) -> None:
        """Invariant I7c. Trace: hawk mounted over the VPN -> another process holds `mount-all.lock` (e.g. a
        manual `fleet mount-all`) -> user ejects hawk in Finder -> lock released.
        The tick that first sees the eject cannot sweep the orphan daemon (lock busy) but already sets
        last_status='manual_detach'; on the next tick the sweep succeeds, the `last_status == "mounted"`
        guard no longer matches, and control falls through to CASE 3, which mounts hawk again.
        Consequence: the cluster login node the user just ejected is re-mounted within seconds.
        Fix: in the sweep branch `continue` whenever `st.get("opt_in_hold")` is set (or make CASE 3 honour
        `opt_in_hold` / `opt_in_only` for opt-in hosts)."""
        with world(S.make_hawk) as w:
            w.premount("hawk")
            w.vpn = True
            run(w, ["tick", "lock", "eject:hawk"])
            steps = run(w, ["lock", "tick", "tick", "t60"])
            self.assertEqual(fx_of(steps, "mount", "hawk"), [], "ejected VPN host was mounted again")

    def test_W1_opt_in_only_host_is_auto_mounted_from_stale_daemon_records_at_startup(self) -> None:
        """Invariant I7d. Trace: an `opt_in_only` host was mounted when the Mac rebooted (or the watcher was
        restarted after a Finder eject): no mounts, but its daemon records are still on disk; the VPN is up
        on the watcher's first tick.
        The orphan-daemon sweep runs with last_status='unknown', so it does not `continue`, and CASE 3
        mounts the host - CASE 3 never checks `m.opt_in_only`.
        Consequence: a host the user marked "never auto-mount" is mounted (an SSH login on a cluster node).
        Fix: after the sweep, `continue` for every opt-in host whose mounts were gone at tick start, or
        check `opt_in_only` / `opt_in_hold` in CASE 3."""
        with world(vault) as w:
            w.premount("vault")
            w.vpn = True
            w.mounted["vault"].clear()  # reboot: kernel mounts are gone, `daemons/vault-Home.json` is not
            w.dead.add("vault-Home")
            steps = run(w, ["tick", "tick", "t60"])
            self.assertEqual(fx_of(steps, "mount", "vault"), [], "opt_in_only host was auto-mounted")

    def test_W2_manual_unmount_is_ignored_when_the_first_probe_after_start_was_missed(self) -> None:
        """Invariant I7c. Trace: watcher (re)starts with hawk mounted and the VPN up; hawk misses that first
        probe (last_status stays 'unknown' because CASE 2 never records what it saw); the user unmounts hawk
        by hand; hawk answers again.
        Manual unmounts are only recognised while last_status == 'mounted', so no hold is set and hawk is
        auto-mounted ~30 s later in the same VPN session.
        Fix: remember "had mounts on the previous tick" (not last_status) to detect a manual unmount."""
        with world(S.make_hawk) as w:
            w.premount("hawk")
            w.vpn = True
            run(w, ["flip:hawk", "unmount:hawk", "flip:hawk"])
            steps = run(w, ["tick"] * 12 + ["t60"])
            self.assertEqual(fx_of(steps, "mount", "hawk"), [], "hand-unmounted VPN host was mounted again")

    def test_W3_hold_set_while_vpn_is_down_blocks_the_next_vpn_session(self) -> None:
        """Invariant L1. Trace: hawk auto-mounted -> VPN drops (one missed probe) -> user ejects hawk in Finder
        before the 3-miss detach -> VPN is back on the very next tick.
        The sweep branch sets `opt_in_hold = True` although the VPN is down; the only place that clears the
        hold is the "unmounted and VPN down" early exit, which never runs because the VPN is already up.
        Consequence: hawk is not auto-connected for the whole new VPN session.
        Fix: only set the hold while `vpn_active`, and clear it whenever a new VPN session is observed."""
        with world(S.make_hawk) as w:
            run(w, ["vpn", "vpn", "eject:hawk", "vpn"])
            run(w, ["tick"] * 10 + ["t60", "t700"])
            self.assertEqual(w.mounted["hawk"], {"Home"}, "hawk never auto-connected in the new VPN session")

    def test_W3_stale_hold_after_a_later_hand_mount_prevents_any_retry_of_a_failed_repair(self) -> None:
        """Invariant L1. Trace: user unmounts hawk by hand (hold) -> mounts it by hand again -> hawk's daemon
        dies and the watcher's repair (unmount + remount) fails once.
        `opt_in_hold` from the earlier unmount is still set, so the retry is skipped forever: the watcher
        itself took the mount away and never brings it back, although the user wanted it mounted.
        Fix: clear `opt_in_hold` whenever the host is seen mounted (CASE 1)."""
        with world(S.make_hawk) as w:
            w.premount("hawk")
            w.vpn = True
            run(w, ["tick", "unmount:hawk", "handmount:hawk", "mode:fail", "die:hawk", "mode:ok"])
            self.assertEqual(w.mounted["hawk"], set())
            run(w, ["tick"] * 10 + ["t60", "t700"])
            self.assertEqual(w.mounted["hawk"], {"Home"}, "the watcher never retried its own failed repair")

    def test_W4_failed_repair_is_retried_every_tick_while_mounts_stay_attached(self) -> None:
        """Invariants I4 / L4. Trace: pc mounted -> force-unmounts start failing (wedged NFS mount) -> the C:
        daemon dies -> the remount fails.
        The repair branch schedules `next_retry_at = now + 15`, but the mounts are still attached, so the
        next tick is CASE 1 again, which zeroes `next_retry_at` before looking at it: unmount + SFTP
        discovery + mount are retried on EVERY 4 s tick, forever.
        Fix: do not reset the backoff at the top of CASE 1 while last_status == 'error', and skip the repair
        while `now < next_retry_at`."""
        with world(S.make_pc) as w:
            run(w, ["tick", "wedge", "mode:fail", "die:pc"])
            steps = run(w, ["tick"] * 10)  # the next 40 s
            self.assertLessEqual(len(fx_of(steps, "mount", "pc")), 3, "repair retried without any backoff")

    def test_W5_mount_landing_on_tailscale_while_lan_answers_remounts_on_every_tick(self) -> None:
        """Invariant L3. Trace: the pc answers the LAN port probe, but the mount ends up on its Tailscale
        address (in `mount_single_machine_root`, SFTP on the LAN address failed and the Tailscale candidate
        worked - e.g. the configured LAN IP now belongs to another device, or macOS Local Network privacy
        blocks ssh/rclone but not the Python probe).
        Every tick then sees "daemon host is Tailscale-only, probe host is LAN" and tears everything down to
        "upgrade back to LAN"; the remount lands on Tailscale again. All drives are unmounted and re-mounted
        every 4 s, forever.
        Fix: remember the host a remount just produced and do not repeat the upgrade until the LAN endpoint
        has been verified by more than the port probe (or apply the normal backoff to this repair)."""
        with world(S.make_pc) as w:
            run(w, ["mode:ok_ts"])
            self.assertEqual(w.mounted["pc"], {"C", "D", "Y"})
            steps = run(w, ["tick"] * 10)
            self.assertEqual(fx_of(steps, "unmount", "pc"), [], "healthy mounts were torn down again and again")

    def test_W6_two_unreachable_ticks_wipe_a_ten_minute_backoff(self) -> None:
        """Invariant I4. Trace: mount fails with permission_denied (retry promised in 600 s) -> the machine
        misses two probes (they need not be consecutive) -> it answers again.
        CASE 4 keeps the backoff only while last_status == 'error' but then overwrites last_status with
        'offline', so the second unreachable tick resets `next_retry_at`, `retry_backoff_sec` and the error
        count. The mount is attempted immediately and the delay restarts at 15 s.
        (The comment there says "reset backoff ONLY if previously mounted/healthy".)
        Fix: keep a separate flag for "last attempt failed" instead of reusing last_status."""
        with world(S.make_pc) as w:
            steps = run(w, ["mode:perm"])
            self.assertEqual(steps[0][1]["actions"][0]["retry_in_sec"], 600.0)
            steps = run(w, ["flip:pc", "tick", "flip:pc"])
            self.assertEqual(fx_of(steps, "mount", "pc"), [], "mount attempted 588 s before the promised retry")

    def test_W7_stale_mount_found_on_wake_is_forgotten_when_the_lock_is_busy(self) -> None:
        """Invariant L6. Trace: pc mounted, its mounts go stale during sleep -> wake tick: the health probe
        says unresponsive, but another process holds `mount-all.lock` at that moment.
        The repair is skipped, CASE 1 has already reset fail_count, and health is only probed on wake or
        after a missed probe - so the dead mount is never looked at again (Finder hangs on it) until the
        next sleep/wake or network blip. The same happens when the repair runs but fails with the mounts
        still attached.
        Fix: remember "needs repair" in the machine state until a repair succeeds."""
        with world(S.make_pc) as w:
            w.premount("pc")
            run(w, ["tick", "stale:pc", "lock", "wake"])
            self.assertIn("pc", w.stale)
            steps = run(w, ["lock"] + ["tick"] * 10 + ["t60", "t700"])
            self.assertNotEqual(fx_of(steps, "mount", "pc"), [], "the stale mount was never repaired")
            self.assertNotIn("pc", w.stale)
            # ...and while it waited for the lock it was not health-probed again on every tick
            with world(S.make_pc) as w2:
                w2.premount("pc")
                run(w2, ["tick", "stale:pc", "lock", "wake"])
                waiting = run(w2, ["tick"] * 10)
                self.assertEqual(fx_of(waiting, "health", "pc"), [], "known-broken mount probed again while waiting")

    def test_W8_drives_that_come_up_late_are_never_mounted(self) -> None:
        """Invariant L7. Trace: pc reconnects with only C: mountable (D: still spinning up, WSL not started);
        the three follow-ups at +15 s, +45 s and +105 s still find only C:; afterwards D: and WSL are fine.
        `partial_retries_left` is exhausted and nothing ever looks again: the PC stays half-mounted until
        it goes offline and back, or the user runs `fleet mount-all`.
        Fix: keep a slow follow-up (e.g. every 10 min) while the last result still listed failed drives."""
        with world(S.make_pc) as w:
            run(w, ["mode:partial", "t60", "t60", "t60", "mode:ok"])
            self.assertEqual(w.mounted["pc"], {"C"})
            run(w, ["tick"] * 5 + ["t700", "t700"])
            self.assertEqual(w.mounted["pc"], {"C", "D", "Y"}, "missing drives were never retried")

    def test_W9_single_drive_eject_leaves_its_daemon_running(self) -> None:
        """Invariant L9. Trace: pc mounted -> user ejects only the WSL drive in Finder.
        Nothing compares daemon records with the mount table per drive, so the `rclone serve nfs` process
        for the ejected drive keeps running (and its empty mount folder stays visible) until the whole
        machine is detached. Ejecting ALL drives, by contrast, is swept (and re-mounted) within one tick.
        Fix: in CASE 1 stop daemons whose own mount point is no longer in the mount table."""
        with world(S.make_pc) as w:
            w.premount("pc")
            run(w, ["tick", "ejectone:pc"] + ["tick"] * 5 + ["wake", "t700"])
            self.assertEqual(w.mounted["pc"], {"C", "D"})
            self.assertNotIn("pc-Y", w._disk_metas, "daemon of the ejected drive is still recorded as running")

    def test_W10_stale_fail_count_port_probes_a_mounted_vpn_host(self) -> None:
        """Invariant I7b. Trace: watcher starts with hawk mounted but the VPN down (one missed probe) -> user
        unmounts hawk -> VPN up, auto-mount fails -> user mounts hawk by hand.
        `fail_count` (1) is never reset on the unmounted paths, so the "mounted over an active VPN: do not
        probe" shortcut is skipped and hawk's sshd gets a port probe. Harmless here (one SYN), but the same
        stale counter would detach after fewer than 3 misses if the next probe failed.
        Fix: reset fail_count whenever a machine is seen unmounted."""
        with world(S.make_hawk) as w:
            w.premount("hawk")
            run(w, ["mode:fail", "unmount:hawk", "vpn"])
            steps = run(w, ["handmount:hawk"])
            self.assertEqual(fx_of(steps, "probe", "hawk"), [], "mounted VPN host was port-probed")

    def test_W11_one_raising_mount_attempt_aborts_the_tick_and_starves_later_machines(self) -> None:
        """Invariant I9. Trace: two LAN machines, both unmounted and reachable; mounting the first raises
        (e.g. ENOSPC while writing the rclone log / daemon record, or the rclone binary vanishing during an
        upgrade - `mount_single_machine_root` does not catch those).
        `reconcile_mounts_once` has no per-machine guard: the exception leaves the tick, no backoff is
        recorded, and every machine listed after the failing one is skipped. `watch_fleet_mounts` logs
        "Watcher tick error" and repeats exactly the same thing 4 s later, forever.
        Consequence: one broken machine keeps all later machines from being mounted or detached.
        Fix: wrap each machine's branch in try/except, record an 'error' backoff, and continue the loop."""
        with world(S.make_pc, S.make_spark) as w:
            w.mode_override["pc"] = "raise"
            results = [w.step("tick") for _ in range(3)]
            self.assertEqual([v for _res, viol in results for v in viol if v.inv == "I9"], [])
            self.assertEqual(w.mounted["spark01"], {"Home"}, "machine after the failing one was never mounted")


    def test_W12_repair_that_cannot_detach_wedged_mounts_backs_off_instead_of_looping(self) -> None:
        """Found while fixing W4/W7. Trace: force-unmounts start failing (wedged NFS) -> a daemon dies.
        The repair could not detach anything, yet its remount "succeeded" (stacked on top), reset the backoff,
        and the next tick saw the same dead daemon: unmount + discovery + mount every 4 s forever.
        Now a repair that leaves mounts attached is a failed repair with the normal backoff."""
        for first in ([], ["mode:ok_ts"]):
            with world(S.make_pc) as w:
                run(w, first + ["tick", "wedge", "die:pc"])
                steps = run(w, ["tick"] * 15)  # the next minute
                self.assertLessEqual(len(fx_of(steps, "mount", "pc")), 2, first)
                self.assertLessEqual(len(fx_of(steps, "unmount", "pc")), 3 * 3, first)

    def test_W13_hold_never_outlives_a_vpn_session_even_while_the_mount_lock_is_busy(self) -> None:
        """Found while fixing W1/W3. Trace: hawk mounted over the VPN -> another process holds the mount lock
        -> user ejects hawk -> VPN drops -> VPN and lock come back. The hold from the eject was only cleared on
        the "no mounts and no daemon records" path, which the busy lock prevented, so the new VPN session
        never auto-connected."""
        with world(S.make_hawk) as w:
            w.premount("hawk")
            w.vpn = True
            run(w, ["lock", "eject:hawk", "vpn"])
            run(w, ["vpn", "lock"] + ["tick"] * 10 + ["t60", "t700"])
            self.assertEqual(w.mounted["hawk"], {"Home"}, "hawk never auto-connected in the new VPN session")


if __name__ == "__main__":
    unittest.main()
