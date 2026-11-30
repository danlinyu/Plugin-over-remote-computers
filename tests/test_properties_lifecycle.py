"""Property tests distilled from the bug history of the mount lifecycle in `remote_fleet.mac_integration`:
the background watcher tick (`reconcile_mounts_once`), detaching one machine (`unmount_machine_mounts`),
VPN-gated cluster hosts, and cache cleanup.

The watcher runs against `FleetWorld` (see `tests/_hermetic.py`): its TCP probes, `diskutil`/`umount` calls,
signals, `ifconfig` runs and health probes are recorded as events, and the properties are stated over those.
Only `mount_single_machine_root` is replaced (by `world.install_fake_mount_root`) so that a "mount" is instant.
This is not a model checker: each test covers the one rule its bug fix established, over random traces."""

from __future__ import annotations

import json
import os
from pathlib import Path
import random
import signal
import sys
from typing import Any, Dict, List, Optional, Set, Tuple
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from _hermetic import FleetWorld, HermeticTestCase, nfc, nfd, rand_case, rand_cgnat_ip, rand_label, rand_lan_ip, rand_word  # noqa: E402

from remote_fleet import mac_integration as mi_mod  # noqa: E402
from remote_fleet.config import FleetConfig, MachineConfig, load_mounts_registry  # noqa: E402
from remote_fleet.mac_integration import (  # noqa: E402
    DAEMON_SCHEMA_VERSION,
    cleanup_remote_fleet_cache,  # the real one: `FleetWorld` replaces the module attribute with a recorder
    mount_all_machines,
    reconcile_mounts_once,
    unmount_machine_mounts,
    watch_fleet_mounts,
)
from remote_fleet.transport import FleetTransport  # noqa: E402

HAWK_HOST = "hawk.csam.montclair.edu"


def spark(rng: random.Random, ident: str = "spark01") -> MachineConfig:
    return MachineConfig(id=ident, name=ident.capitalize(), lan_host=rand_lan_ip(rng), user="danlinyu", os="linux", tags=["linux", "gpu"])


def windows_pc(rng: random.Random) -> MachineConfig:
    return MachineConfig(id="pc", name="Home PC", lan_host=rand_lan_ip(rng), user="danli", os="windows")


def hawk(**extra: Any) -> MachineConfig:
    return MachineConfig(id="hawk", name="Montclair Hawk (Slurm)", lan_host=HAWK_HOST, user="yud", os="linux", tags=["hpc", "slurm", "vpn"], **extra)


def actions_of(result: Dict[str, Any]) -> List[Tuple[str, str]]:
    return [(a["machine_id"], a["action"]) for a in result["actions"]]


def mounts_of(world: FleetWorld, machine_id: str) -> List[str]:
    prefix = str(world.root / machine_id)
    return sorted(mp for mp in world.mounted if mp == prefix or mp.startswith(prefix + os.sep))


class OfflineDetachProperties(HermeticTestCase):
    def test_a_mounted_machine_is_detached_on_exactly_the_third_consecutive_missed_probe(self) -> None:
        """f71393d + 8c471a9: mounts of a machine that went away stayed attached until macOS showed "Server
        connections interrupted"; the first watcher then detached after two misses and tore healthy mounts down
        on Wi-Fi/mDNS blips. Misses one and two only ask for a fast re-check, any answer resets the count, the
        third consecutive miss detaches everything (unmount before stopping daemons), and an offline machine is
        left completely alone until it answers again."""
        rng = random.Random(0xF71393D)
        world = FleetWorld(self)
        world.install_fake_mount_root()
        for i in range(24):
            machine = rng.choice([spark(rng), windows_pc(rng)])
            world.reset([machine])
            world.set_machine_up(machine)
            world.mount_plan(machine)
            container = world.root / machine.id
            inode = container.stat().st_ino
            mounted, misses, now = True, 0, 100.0
            trace: List[bool] = []
            for _step in range(45):
                reach = rng.random() < 0.55
                trace.append(reach)
                world.set_machine_up(machine, reach)
                del world.events[:]
                daemon_pids = set(world.procs)
                now += rng.choice([1.2, 4.0])
                with self.case(i=i, machine=machine.id, trace=trace):
                    result = world.tick(now)
                    acts = actions_of(result)
                    quiet = not (world.of("unmount") or world.of("kill") or world.of("mount-root"))
                    if mounted and reach:
                        misses = 0
                        self.assertEqual(acts, [])
                        self.assertFalse(result["needs_fast_recheck"])
                        self.assertTrue(quiet)
                    elif mounted:
                        misses += 1
                        if misses < 3:
                            self.assertEqual(acts, [(machine.id, "probe_missed")])
                            self.assertTrue(result["needs_fast_recheck"], "a miss must be re-checked quickly")
                            self.assertTrue(quiet and mounts_of(world, machine.id), "detached too early")
                        else:
                            self.assertEqual(acts, [(machine.id, "detached_offline")])
                            self.assertEqual(mounts_of(world, machine.id), [])
                            self.assertEqual(list(world.daemons.glob(f"{machine.id}-*.json")), [])
                            self.assertEqual(set(world.kills()), daemon_pids)
                            self.assertLess(max(world.index_of("unmount")), min(world.index_of("kill")), "unmount BEFORE kill")
                            mounted, misses = False, 0
                    elif reach:
                        self.assertEqual(acts, [(machine.id, "mounted_online")])
                        self.assertEqual(len(world.of("mount-root")), 1)
                        mounted = True
                    else:
                        self.assertEqual(acts, [])
                        self.assertTrue(quiet, "an offline machine must be left alone")
                        self.assertFalse(result["needs_fast_recheck"])
                    self.assertEqual(container.stat().st_ino, inode, "the Finder-favourited container was replaced")

    def test_detaching_one_machine_unmounts_before_killing_and_touches_nothing_else(self) -> None:
        """2d214f3 + 555f647 + ce04ae0 + f71393d + 8c471a9: killing an `rclone serve nfs` daemon under a live
        mount wedges Finder, deleting `~/RemoteComputers/<id>` breaks its sidebar bookmark ("original item can't
        be found"), a recorded PID may belong to Finder after a reboot, and the remembered drive list must
        survive the detach. Whatever the machine looked like: unmount first, then stop only daemons whose mount
        is gone and that still are rclone, keep the container, the user's files and the other machines."""
        rng = random.Random(0x555F647)
        world = FleetWorld(self)
        for i in range(80):
            world.reset()
            is_windows = rng.random() < 0.5
            machine_id = "pc" if is_windows else "spark01"
            names = rng.sample(list("CDEFGHY") if is_windows else ["Home", "raid", "data"], rng.randint(1, 3))
            container = world.root / machine_id
            mount_points = {name: world.add_mount(machine_id, name, host="192.168.68.70", remote=name) for name in names}
            pids = {name: json.loads((world.daemons / f"{machine_id}-{name}.json").read_text())["pid"] for name in names}
            world.add_container_registry(machine_id, "C:/Users/danli" if is_windows else "/home/danlinyu", known_drives="C,D,E", known_wsl="[]")
            (container / ".metadata_never_index").touch()
            for link, dest in (("Home", "C/Users/danli"), ("WSL", "Y"), ("Projects", "Home/projects"), ("Workspace", "Home/workspace")):
                if link not in names and rng.random() < 0.6:
                    (container / link).symlink_to(dest)
            stale = container / "Z"
            stale.mkdir()
            (stale / ".DS_Store").write_text("x", encoding="utf-8")
            precious = container / "My Notes"
            precious.mkdir()
            (precious / "thesis.tex").write_text("irreplaceable", encoding="utf-8")
            bystander = world.add_mount("spark03", "Home", host="spark03.local", remote="/home/danlinyu")
            bystander_pid = max(world.procs)
            busy = {mount_points[n] for n in names if rng.random() < 0.2}
            recycled = {n for n in names if mount_points[n] not in busy and rng.random() < 0.2}
            for name in recycled:
                world.procs[pids[name]] = "/System/Library/CoreServices/Finder.app/Contents/MacOS/Finder"
            world.unmount_hook = lambda tool, target: 1 if Path(target) in busy else world._unmount_ok(tool, target)
            inode = container.stat().st_ino
            registry_before = load_mounts_registry()
            with self.case(i=i, machine=machine_id, names=names, busy=sorted(map(str, busy)), recycled=sorted(recycled)):
                result = unmount_machine_mounts(machine_id, container)
                self.assertEqual(result["ok"], not busy)
                self.assertEqual(result["still_mounted"], sorted(str(p) for p in busy))
                self.assertEqual(result["unmounted"], sorted(str(mount_points[n]) for n in names if mount_points[n] not in busy))
                self.assertEqual(mounts_of(world, machine_id), sorted(str(p) for p in busy))
                expected_kills = {pids[n] for n in names if mount_points[n] not in busy and n not in recycled}
                self.assertEqual(set(world.kills()), expected_kills)
                self.assertTrue(all(e[2] == signal.SIGTERM for e in world.of("kill")))
                if world.kills():
                    self.assertLess(max(world.index_of("unmount")), min(world.index_of("kill")), "unmount BEFORE kill")
                for name in names:
                    meta = world.daemons / f"{machine_id}-{name}.json"
                    self.assertEqual(meta.exists(), mount_points[name] in busy, "daemon record must follow its mount")
                # the container and everything that is the user's survives
                self.assertEqual(container.stat().st_ino, inode)
                self.assertTrue((container / ".metadata_never_index").is_file())
                self.assertEqual((precious / "thesis.tex").read_text(encoding="utf-8"), "irreplaceable")
                self.assertFalse(stale.exists(), "an empty leftover drive folder should be tidied away")
                self.assertEqual([p.name for p in container.iterdir() if p.is_symlink()], [])
                # registry: children of detached mounts are pruned, the container entry keeps its memory
                registry = load_mounts_registry()
                self.assertEqual(registry[str(container)], registry_before[str(container)])
                for name in names:
                    self.assertEqual(str(mount_points[name]) in registry, mount_points[name] in busy)
                # the other machine is untouched
                self.assertIn(str(bystander), world.mounted)
                self.assertIn(bystander_pid, world.procs)
                self.assertIn(str(bystander), registry)
                self.assertTrue((world.daemons / "spark03-Home.json").is_file())


class RetryPolicyProperties(HermeticTestCase):
    def _failing_plan(self, permission_denied: bool) -> Any:
        def plan(machine: MachineConfig) -> Dict[str, Any]:
            out: Dict[str, Any] = {"ok": False, "machine_id": machine.id, "error": "SSH auth failed on host: Permission denied (publickey)"}
            if permission_denied:
                out["permission_denied"] = True
            return out

        return plan

    def _run_failing_trace(self, rng: random.Random, world: FleetWorld, variant: str, missed_probes: bool) -> List[Tuple[float, float]]:
        """Tick for 40 minutes against a machine whose mount always fails; return [(time, announced retry delay)]."""
        machine = hawk() if variant == "opt-in" else spark(rng)
        world.reset([machine])
        world.mount_plan = self._failing_plan(variant == "permission")
        world.vpn = variant == "opt-in"
        failures: List[Tuple[float, float]] = []
        now = 1000.0
        while now < 3400.0:
            now += rng.uniform(2.0, 20.0)
            world.set_machine_up(machine, not (missed_probes and rng.random() < 0.15))
            result = world.tick(now)
            for action in result["actions"]:
                self.assertEqual(action["action"], "mount_failed")
                failures.append((now, float(action["retry_in_sec"])))
        self.assertEqual(len(world.of("mount-root")), len(failures))
        return failures

    def test_failed_auto_mounts_back_off_and_never_retry_early(self) -> None:
        """8c471a9 + 53cb4ac: a machine whose port 22 answered but whose mount kept failing was retried every
        10 s (capped at 2 min). Retries go 15, 30, 60, 120 s and then every 10 minutes; a permission problem goes
        to 10 minutes at once and a VPN/cluster host after one quick retry; and no attempt is ever made before
        the announced delay has passed."""
        rng = random.Random(0x53CB4AC)
        world = FleetWorld(self)
        world.install_fake_mount_root()
        expected = {
            "normal": [15.0, 30.0, 60.0, 120.0] + [600.0] * 10,
            "permission": [600.0] * 10,
            "opt-in": [15.0] + [600.0] * 10,
        }
        for i in range(12):
            variant = ("normal", "permission", "opt-in")[i % 3]
            failures = self._run_failing_trace(rng, world, variant, missed_probes=False)
            with self.case(i=i, variant=variant, failures=failures):
                self.assertGreaterEqual(len(failures), 4, "the watcher must keep trying")
                self.assertEqual([retry for _t, retry in failures], expected[variant][: len(failures)])
                for (t0, retry), (t1, _next) in zip(failures, failures[1:]):
                    self.assertGreaterEqual(t1 - t0, retry, "retried before the announced delay")
                    self.assertLessEqual(t1 - t0, retry + 20.0, "retry is overdue")

    def test_missed_probes_never_shorten_or_restart_a_pending_mount_backoff(self) -> None:
        """Was a REAL BUG (fixed in fbd6683, model-checker id W6): 8c471a9's fix ("reset backoff ONLY if previously mounted/healthy") does not hold. The
        unmounted+unreachable branch still ends with `last_status = "offline"`, so the SECOND missed probe after
        a failure (consecutive or not) no longer sees "error" and wipes both the pending delay and the error
        count. Minimal counterexample, one ordinary machine whose mount always fails: t=0 mount fails ("retry in
        15 s"); t=4 and t=8 port 22 does not answer; t=12 it answers -> the mount is attempted again after 12 s,
        and the next announced delay is 15 s again. With probes alternating miss/answer the host is re-mounted
        (several SSH/SFTP sessions each time) every ~16 s forever and never reaches the 30/60/120/600 s tiers,
        which is exactly the flapping-host retry storm the fix was meant to stop."""
        rng = random.Random(0xBAD)
        world = FleetWorld(self)
        world.install_fake_mount_root()
        for i in range(6):
            failures = self._run_failing_trace(rng, world, "normal", missed_probes=True)
            with self.case(i=i, failures=failures):
                delays = [retry for _t, retry in failures]
                self.assertEqual(delays, sorted(delays), "the delay must not fall back while the mount keeps failing")
                for (t0, retry), (t1, _next) in zip(failures, failures[1:]):
                    self.assertGreaterEqual(t1 - t0, retry, "retried before the announced delay")

    def test_a_partial_mount_gets_a_bounded_number_of_spaced_follow_ups(self) -> None:
        """f2ff522 + 8c471a9: right after the PC boots, WSL (`Y:`) or secondary drives are not ready; the watcher
        mounted what was there and never looked again, so drives stayed missing until the next reboot. A partial
        result (failed drives, drive list from the fallback, or just `C:` without WSL) is followed up after 15 s,
        then 30 s, then 60 s, three times at most, and never once a complete result has been seen."""
        rng = random.Random(0xF2FF522)
        world = FleetWorld(self)
        world.install_fake_mount_root()
        for i in range(20):
            machine = windows_pc(rng)
            world.reset([machine])
            world.set_machine_up(machine)
            host = machine.lan_host
            kinds = ["failed", "fallback", "c-only", "error", "complete"]
            startup = i % 4 == 3  # the watcher starts and finds only `C` mounted from an interrupted boot
            script = [rng.choice(kinds[:3] + ["complete"])] + [rng.choice(kinds) for _ in range(6)]
            calls: List[Tuple[float, str]] = []
            clock = {"now": 500.0}

            def plan(m: MachineConfig) -> Dict[str, Any]:
                kind = script[min(len(calls), len(script) - 1)]
                calls.append((clock["now"], kind))
                if kind == "error":
                    return {"ok": False, "machine_id": m.id, "error": "sshd hiccup"}
                world.add_mount(m.id, "C", host=host, remote="C:/")
                out: Dict[str, Any] = {"ok": True, "machine_id": m.id, "mount_point": str(world.root / m.id), "drives": ["C:/"]}
                if kind == "failed":
                    world.add_mount(m.id, "D", host=host, remote="D:/")
                    out.update(drives=["C:/", "D:/"], failed_drives=["Y: (WSL Ubuntu): cold-booting"])
                elif kind == "fallback":
                    world.add_mount(m.id, "D", host=host, remote="D:/")
                    out.update(drives=["C:/", "D:/"], sftp_fallback=True, wsl_mounts=[{"mount_name": "Y", "distro": "Ubuntu"}])
                elif kind == "complete":
                    world.add_mount(m.id, "D", host=host, remote="D:/")
                    world.add_mount(m.id, "Y", host=host, remote="wsl://Ubuntu/")
                    out.update(drives=["C:/", "D:/"], wsl_mounts=[{"mount_name": "Y", "distro": "Ubuntu"}])
                return out

            world.mount_plan = plan
            if startup:
                world.add_mount(machine.id, "C", host=host, remote="C:/")
                calls.append((clock["now"], "startup"))
            while clock["now"] < 900.0:
                clock["now"] += rng.uniform(2.0, 6.0)
                world.tick(clock["now"])
            with self.case(i=i, startup=startup, script=script, calls=calls):
                kinds_seen = [kind for _t, kind in calls]
                times = [t for t, _kind in calls]
                first_complete = kinds_seen.index("complete") if "complete" in kinds_seen else None
                if first_complete is not None:
                    self.assertEqual(len(calls), first_complete + 1, "a complete mount must end the follow-ups")
                follow_ups = len(calls) - 1
                self.assertLessEqual(follow_ups, 2 if startup else 3)
                if first_complete is None:
                    self.assertEqual(follow_ups, 2 if startup else 3, "a partial mount must be followed up")
                minimum_gaps = [2.0, 15.0] if startup else [15.0, 30.0, 60.0]
                for k in range(follow_ups):
                    gap = times[k + 1] - times[k]
                    self.assertGreaterEqual(gap, minimum_gaps[k], f"follow-up {k + 1} came too early")
                    self.assertLessEqual(gap, minimum_gaps[k] + 2 * 6.0 + (15.0 if startup and k == 1 else 0.0), f"follow-up {k + 1} came too late")


class OptInHostProperties(HermeticTestCase):
    def test_a_vpn_gated_cluster_host_is_only_touched_when_the_rules_allow_it(self) -> None:
        """8c471a9 + 50141c3 + 53cb4ac: `hawk` (campus VPN, Slurm login node with fail2ban) was first probed and
        mounted like a home machine, then never auto-mounted, then port-22 probed every 4 s while mounted, then
        re-mounted behind the user's back after a manual eject, with `ifconfig` spawned on every tick. Over
        random VPN/eject/wake/flap traces: no packet while the VPN is down and nothing is mounted; no packet
        while mounted over a live VPN; mounts only with the VPN up and no manual-eject hold; the hold lasts until
        the VPN session ends; detach once the VPN is gone; and one `ifconfig` per interface change."""
        rng = random.Random(0x50141C3)
        world = FleetWorld(self)
        world.install_fake_mount_root()
        for i in range(24):
            world.reset([hawk()])
            now, hold, prev_missed = 100.0, False, False
            scans_allowed, eligible_streak, vpn_down_streak = 1, 0, 0
            reachable = False
            trace: List[str] = []
            total_ifconfig = 0
            for _step in range(70):
                event = rng.choices(["none", "vpn", "eject", "wake", "flap"], weights=[6, 2, 1, 1, 1])[0]
                mounted_before = bool(mounts_of(world, "hawk"))
                if event == "vpn":
                    world.vpn = not world.vpn
                    reachable = world.vpn
                    scans_allowed += 1
                elif event == "flap" and world.vpn:
                    reachable = not reachable
                elif event == "eject" and mounted_before:
                    world.user_ejects("hawk", keep_daemons=rng.random() < 0.5)
                    hold = True
                elif event == "wake":
                    scans_allowed += 1
                else:
                    event = "none"
                trace.append(event)
                (world.set_up if reachable else world.set_down)(HAWK_HOST)
                mounted_before = bool(mounts_of(world, "hawk"))
                recorded_before = bool(list(world.daemons.glob("hawk-*.json")))
                del world.events[:]
                now += 4.0
                with self.case(i=i, trace=trace, vpn=world.vpn, reachable=reachable, hold=hold):
                    result = world.tick(now, force_health_check=(event == "wake"))
                    probes = world.connects()
                    mount_calls = world.of("mount-root")
                    total_ifconfig += len(world.of("ifconfig"))
                    if not world.vpn and not mounted_before and not recorded_before:
                        self.assertEqual(probes, [], "probed the cluster while the VPN is down")
                        self.assertEqual(result["actions"], [])
                    if world.vpn and mounted_before and event != "wake" and not prev_missed:
                        self.assertEqual(probes, [], "port-22 probe of a mounted cluster host (fail2ban)")
                    if mount_calls:
                        self.assertTrue(world.vpn, "mounted without a VPN")
                        self.assertFalse(mounted_before)
                        self.assertFalse(hold, "re-mounted after the user ejected it in this VPN session")
                        self.assertEqual(actions_of(result), [("hawk", "mounted_online")])
                    self.assertLessEqual(total_ifconfig, scans_allowed, "ifconfig must not run on every tick")
                    prev_missed = ("hawk", "probe_missed") in actions_of(result)
                    if not world.vpn:
                        hold = False  # that VPN session is over
                    mounted_after = bool(mounts_of(world, "hawk"))
                    eligible_streak = eligible_streak + 1 if (world.vpn and reachable and not hold and not mounted_after) else 0
                    self.assertLess(eligible_streak, 10, "VPN up and host reachable, yet never auto-connected")
                    vpn_down_streak = vpn_down_streak + 1 if not world.vpn else 0
                    if vpn_down_streak >= 4:
                        self.assertFalse(mounted_after, "still mounted long after the VPN went away")

    def test_an_explicit_opt_in_only_host_is_never_touched_by_the_watcher(self) -> None:
        """53cb4ac: with VPN auto-connect in place, `"opt_in_only": true` hosts were auto-mounted too. The watcher
        never probes or mounts such a host, whatever the VPN and the host are doing."""
        rng = random.Random(0x0471)
        world = FleetWorld(self)
        world.install_fake_mount_root()
        for i in range(10):
            tags = rng.choice([["hpc", "slurm", "vpn"], [], ["gpu"]])
            machine = MachineConfig(id="lab", name="Lab", lan_host=rng.choice([HAWK_HOST, rand_lan_ip(rng)]), os="linux", tags=tags, opt_in_only=True)
            world.reset([machine])
            now = 100.0
            for _step in range(60):
                world.vpn = rng.random() < 0.7
                world.set_machine_up(machine, rng.random() < 0.7)
                now += 4.0
                with self.case(i=i, tags=tags, vpn=world.vpn):
                    result = world.tick(now, force_health_check=rng.random() < 0.1)
                    self.assertEqual(result["actions"], [])
            self.assertEqual(world.connects(), [])
            self.assertEqual(world.of("mount-root"), [])


class StaleSessionProperties(HermeticTestCase):
    def test_a_dead_macos_session_stops_the_tick_at_once(self) -> None:
        """8c471a9: after a WindowServer reset the watcher's session is dead; every mount fails with `No user
        exists for uid 501` and the watcher looped on it overnight until the Mac hung. The first such error ends
        the tick (`stale_session`), and no further machine is attempted."""
        rng = random.Random(0x5E55)
        world = FleetWorld(self)
        world.install_fake_mount_root()
        for i in range(60):
            machines = [spark(rng, f"spark0{n}") for n in range(1, rng.randint(2, 6))]
            world.reset(machines)
            for machine in machines:
                world.set_machine_up(machine)
            victim = rng.randrange(len(machines))
            message = rng.choice(["", "rclone SFTP preflight failed: ", "ssh: "]) + rand_case(rng, "No user exists for uid") + f" {rng.randint(500, 600)}" + rng.choice(["", "\r\n", "; giving up"])

            def plan(m: MachineConfig) -> Dict[str, Any]:
                if m.id == machines[victim].id:
                    return {"ok": False, "machine_id": m.id, "error": message}
                return world.default_mount_plan(m)

            world.mount_plan = plan
            with self.case(i=i, machines=[m.id for m in machines], victim=victim, message=message):
                result = world.tick(100.0)
                self.assertFalse(result["ok"])
                self.assertTrue(result.get("stale_session"))
                self.assertEqual([e[1] for e in world.of("mount-root")], [m.id for m in machines[: victim + 1]])
                self.assertEqual(actions_of(result), [(m.id, "mounted_online") for m in machines[:victim]])

    def test_the_watcher_exits_instead_of_ticking_when_its_user_session_is_gone(self) -> None:
        """8c471a9: `watch_fleet_mounts` checks the session before every tick (`pwd.getpwuid`) and exits cleanly
        (status 0, so the host app exits too) instead of probing and mounting from a dead session."""
        world = FleetWorld(self)
        world.install_fake_mount_root()
        rng = random.Random(1)
        machine = spark(rng)
        self.cfg_dir.mkdir(parents=True, exist_ok=True)
        (self.cfg_dir / "fleet.json").write_text(json.dumps(FleetConfig(machines=[machine]).to_dict()), encoding="utf-8")
        world.set_machine_up(machine)
        failures = [KeyError("getpwuid(): uid not found: 501"), OSError("No user exists for uid 501"), RuntimeError("x")]
        for failure in failures:  # exhaustive over the ways the lookup fails
            del world.events[:]
            with self.case(failure=repr(failure)), mock.patch("pwd.getpwuid", side_effect=failure):
                self.assertEqual(watch_fleet_mounts(base_dir=world.root, once=True), 0)
                self.assertEqual(world.connects(), [])
                self.assertEqual(world.of("mount-root"), [])
        self.assertEqual(watch_fleet_mounts(base_dir=world.root, once=True), 0)  # control: a healthy session ticks
        self.assertEqual([e[1] for e in world.of("mount-root")], [machine.id])


class HealthCheckProperties(HermeticTestCase):
    def _mounted_machine(self, rng: random.Random, world: FleetWorld) -> Tuple[MachineConfig, str, List[str]]:
        if rng.random() < 0.5:
            machine, primary = windows_pc(rng), "C"
            names = ["C"] + rng.sample(list("DEFGHIJKL"), rng.randint(1, 5)) + rng.sample(["Y"], rng.randint(0, 1))
        else:
            machine, primary = spark(rng), "Home"
            names = ["Home"] + rng.sample(["raid", "data", "scratch", "Archive"], rng.randint(0, 4))
        rng.shuffle(names)
        world.reset([machine])
        world.set_machine_up(machine)
        for name in names:
            world.add_mount(machine.id, name, host=machine.lan_host, remote=name)
        return machine, primary, names

    def test_wake_from_sleep_probes_only_the_primary_mount_and_repairs_cleanly(self) -> None:
        """2d214f3 + f71393d: liveness used a cached `listdir` (always "fine" on macOS NFS) or probed every mount,
        spinning up every parked HDD of the PC. After wake exactly one uncached lookup is made, on the primary
        mount (`C` / `Home`); only if that one is dead is the machine detached (unmount, then kill) and mounted
        again."""
        rng = random.Random(0x2D21)
        world = FleetWorld(self)
        world.install_fake_mount_root()
        for i in range(60):
            machine, primary, names = self._mounted_machine(rng, world)
            stale_names = [n for n in names if rng.random() < 0.3]
            world.stale_mounts = {str(world.mount_dir(machine.id, n)) for n in stale_names}
            steady = world.tick(100.0)
            with self.case(i=i, machine=machine.id, names=names, stale=stale_names):
                self.assertEqual(steady["actions"], [])
                self.assertEqual(world.of("health-probe"), [], "a steady tick must not touch the mounts at all")
                del world.events[:]
                woke = world.tick(104.0, force_health_check=True)
                self.assertEqual([e[1] for e in world.of("health-probe")], [str(world.mount_dir(machine.id, primary))])
                if primary in stale_names:
                    self.assertEqual(actions_of(woke), [(machine.id, "remounted")])
                    self.assertEqual(sorted(world.unmounted()), sorted(str(world.mount_dir(machine.id, n)) for n in names))
                    order = [e[0] for e in world.events if e[0] in ("unmount", "kill", "mount-root")]
                    self.assertEqual(order, ["unmount"] * len(names) + ["kill"] * len(names) + ["mount-root"])
                else:
                    self.assertEqual(woke["actions"], [])
                    self.assertEqual(world.of("unmount") + world.of("kill") + world.of("mount-root"), [])

    def test_outdated_or_orphaned_daemons_are_replaced_and_only_a_tailscale_mount_is_moved_back_to_lan(self) -> None:
        """6232723 + cb04cdb + acd21c9: daemons started with flags a later version found harmful (schema bump)
        kept running forever; and ANY difference between the recorded host and the probed one tore down healthy
        LAN mounts on a probe blip. A mount is replaced when its daemon is from an older schema or gone, or when
        it runs over Tailscale although the LAN answers again; a LAN mount is judged by its health alone."""
        rng = random.Random(0xCB04CDB)
        world = FleetWorld(self)
        world.install_fake_mount_root()
        for i in range(120):
            machine, primary, names = self._mounted_machine(rng, world)
            machine.tailscale_host = rand_cgnat_ip(rng)
            world.enable_tailscale()
            world.set_up(machine.tailscale_host)
            scenario = rng.choice(["current", "old-schema", "no-schema", "dead-daemon", "ts-mount-lan-back", "lan-mount-ts-only", "alias"])
            victim = rng.choice(names)
            meta_path = world.daemons / f"{machine.id}-{victim}.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if scenario == "old-schema":
                meta["schema"] = rng.randint(0, DAEMON_SCHEMA_VERSION - 1)
            elif scenario == "no-schema":
                del meta["schema"]
            elif scenario == "dead-daemon":
                del world.procs[meta["pid"]]
            elif scenario == "ts-mount-lan-back":
                meta["host"] = machine.tailscale_host
            elif scenario == "lan-mount-ts-only":
                world.set_down(machine.lan_host)
            elif scenario == "alias":
                meta["host"] = "danlin-hud.local"  # mounted through another LAN name of the same machine
            meta_path.write_text(json.dumps(meta), encoding="utf-8")
            expect_remount = scenario in ("old-schema", "no-schema", "dead-daemon", "ts-mount-lan-back")
            with self.case(i=i, scenario=scenario, machine=machine.id, names=names, victim=victim):
                result = world.tick(100.0)
                if expect_remount:
                    self.assertEqual(actions_of(result), [(machine.id, "remounted")])
                    self.assertEqual(len(world.of("mount-root")), 1)
                    self.assertLess(max(world.index_of("unmount")), world.index_of("mount-root")[0])
                else:
                    self.assertEqual(result["actions"], [])
                    self.assertEqual(world.of("unmount") + world.of("kill") + world.of("mount-root"), [])


class ExternalVolumeProperties(HermeticTestCase):
    def test_nothing_is_created_or_probed_while_the_external_volume_is_not_mounted(self) -> None:
        """7617c8b + a748de1: with `~/RemoteComputers` on an external SSD, the login-time `mkdir` created
        `/Volumes/X10 Pro` before the disk appeared, so macOS mounted the real disk as `/Volumes/X10 Pro 1`; the
        later check spawned a second `/sbin/mount` per tick. Until the volume is in the mount table the answer
        is "waiting", from one table read, with no directory created and no machine probed."""
        rng = random.Random(0x7617)
        machine = spark(rng)
        world = FleetWorld(self, [machine])
        world.install_fake_mount_root()
        world.set_machine_up(machine)
        empty = FleetConfig(machines=[])
        for i in range(120):
            volume = rng.choice(["X10 Pro", "Données " + rand_word(rng), "T7-" + rand_word(rng), "数据盘", "Disk (2)"])
            root = Path("/Volumes") / volume / "MovedFromInternal" / "RemoteComputers"
            del world.events[:]
            world.mounted.clear()
            world.table_reads = 0
            with self.case(i=i, volume=volume, root=str(root)):
                waiting = reconcile_mounts_once(world.config, world.transport, root, root, {}, now_mono=100.0)
                self.assertEqual(waiting.get("waiting_for_volume"), str(Path("/Volumes") / volume))
                self.assertEqual(waiting["actions"], [])
                self.assertEqual(world.table_reads, 1, "one mount-table read per tick")
                summary = mount_all_machines(world.config, world.transport, base_dir=root, from_launchd=True)
                self.assertEqual(summary.get("waiting_for_volume"), str(Path("/Volumes") / volume))
                self.assertEqual(summary["results"], [])
                self.assertEqual(world.events, [], "nothing may be probed, spawned or mounted while waiting")

                # Once the kernel lists the volume (in whichever Unicode form), the tick proceeds.
                world.mounted[rng.choice([nfc, nfd])(str(Path("/Volumes") / volume))] = "apfs, local, nodev, nosuid, journaled"
                proceeding = reconcile_mounts_once(empty, FleetTransport(empty), root, root, {}, now_mono=104.0)
                self.assertNotIn("waiting_for_volume", proceeding)


class CacheCleanupProperties(HermeticTestCase):
    def test_cleanup_removes_exactly_what_no_live_daemon_owns(self) -> None:
        """64e603d + a748de1: per-mount caches, logs and daemon records of mounts that no longer exist piled up
        on the internal disk (11 GB of NFS handles). Cleanup removes everything keyed by a mount without a live
        rclone daemon, nothing keyed by a live one, nothing it does not know, and a dry run reports the same
        without deleting."""
        rng = random.Random(0x64E603D)
        world = FleetWorld(self)
        cache = self.home / ".cache" / "remote-fleet"
        for i in range(40):
            world.reset()
            stems: Dict[str, str] = {}
            for n in range(rng.randint(1, 7)):
                stem = f"{rng.choice(['pc', 'spark01', 'hawk'])}-{rng.choice('CDEY')}{n}"
                kind = stems[stem] = rng.choice(["live", "dead", "recycled", "garbled"])
                pid = world.new_pid()
                if kind == "live":
                    world.procs[pid] = f"/fake/bin/rclone serve nfs :sftp:/ --nfs-cache-dir {cache}/nfs-handles/{stem}"
                elif kind == "recycled":
                    world.procs[pid] = "/Applications/Safari.app/Contents/MacOS/Safari"
                meta = json.dumps({"schema": DAEMON_SCHEMA_VERSION, "pid": pid, "mount_point": f"/x/{stem}"})
                (world.daemons / f"{stem}.json").write_text("{not json" if kind == "garbled" else meta, encoding="utf-8")
                for sub in ("nfs-handles", "vfs-cache"):
                    (cache / sub / stem / "aa").mkdir(parents=True)
                    (cache / sub / stem / "aa" / "blob").write_bytes(b"x" * rng.randint(1, 5000))
                (cache / f"rclone-{stem}.log").write_text("log\n" * rng.randint(1, 50), encoding="utf-8")
            orphan = f"gone-{rand_word(rng)}"
            (cache / "nfs-handles" / orphan).mkdir(parents=True)
            (cache / "nfs-handles" / orphan / "h").write_bytes(b"y" * 100)
            (cache / "automount.log").write_text("old\n", encoding="utf-8")
            keep = [cache / "watcher.log", cache / "mount-all.lock", cache / "my-own-notes.txt", self.home / "Documents" / "thesis.tex", self.cfg_dir / "fleet.json"]
            for path in keep:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("keep me", encoding="utf-8")

            def owned(stem: str) -> List[Path]:
                return [world.daemons / f"{stem}.json", cache / "nfs-handles" / stem, cache / "vfs-cache" / stem, cache / f"rclone-{stem}.log"]

            def snapshot() -> List[str]:
                return sorted(str(p) for p in self.home.rglob("*"))

            before = snapshot()
            with self.case(i=i, stems=stems):
                preview = cleanup_remote_fleet_cache(home_dir=self.home, dry_run=True)
                self.assertEqual(snapshot(), before, "a dry run deleted something")
                done = cleanup_remote_fleet_cache(home_dir=self.home)
                self.assertEqual((preview["removed_count"], preview["freed_bytes"]), (done["removed_count"], done["freed_bytes"]))
                self.assertEqual(sorted(r["path"] for r in preview["removed"]), sorted(r["path"] for r in done["removed"]))
                self.assertEqual(done["live_mounts"], sorted(s for s, kind in stems.items() if kind == "live"))
                for stem, kind in stems.items():
                    for path in owned(stem):
                        self.assertEqual(path.exists(), kind == "live", f"{path} ({kind})")
                self.assertFalse((cache / "nfs-handles" / orphan).exists())
                self.assertFalse((cache / "automount.log").exists())
                for path in keep:
                    self.assertEqual(path.read_text(encoding="utf-8"), "keep me")
                self.assertEqual(world.kills(), [], "cleanup never signals a process")
                again = cleanup_remote_fleet_cache(home_dir=self.home)
                self.assertEqual(again["removed_count"], 0, "a second cleanup has nothing left to do")


if __name__ == "__main__":
    unittest.main()
