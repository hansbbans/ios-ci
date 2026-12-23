#!/usr/bin/env python3
from contextlib import redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import call, patch

sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("simulator_session", Path(__file__).resolve().parents[1] / "scripts" / "ios-simulator-session.py")
session = importlib.util.module_from_spec(spec)
spec.loader.exec_module(session)
# The script's ::warning:: lines must not become annotations on every tooling run.
session.print = lambda *args, **kwargs: None

NAME = "ExampleApp CI"
FLAGS = ["--name", NAME, "--slug", "example-app"]
IOS_26 = "com.apple.CoreSimulator.SimRuntime.iOS-26-5"
IOS_27 = "com.apple.CoreSimulator.SimRuntime.iOS-27-2"
BOOT = call(["xcrun", "simctl", "boot", "owned"], check=True)
WAIT = call(["xcrun", "simctl", "bootstatus", "owned", "-b"], check=True, timeout=session.BOOT_TIMEOUT_SECONDS)
SHUTDOWN = call(["xcrun", "simctl", "shutdown", "owned"], check=True)


def ci_device(state="Shutdown", udid="owned"):
    return {"name": NAME, "udid": udid, "state": state}


class SimulatorOwnershipTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict(os.environ, {}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    def test_flags_work_before_and_after_either_command(self):
        for argv in (["start", *FLAGS], [*FLAGS, "start"], ["finish", *FLAGS, "record"],
                     ["finish", "record", *FLAGS], [*FLAGS, "finish", "record"]):
            args = session.parse_args(argv)
            self.assertEqual((args.name, args.slug), (NAME, "example-app"))
            self.assertEqual((args.device_type, args.boot_timeout), ("iPhone 17", 300))
            self.assertEqual(args.ownership_file, "record" if args.action == "finish" else None)

    def test_flags_override_environment_defaults(self):
        with patch.dict(os.environ, {"IOS_SIMULATOR_NAME": "Example", "IOS_SIMULATOR_SLUG": "a.b_c-9",
                                     "IOS_SIMULATOR_DEVICE_TYPE": "iPhone 18", "IOS_SIMULATOR_BOOT_TIMEOUT_SECONDS": "25"}):
            args = session.parse_args(["start"])
            self.assertEqual((args.name, args.slug, args.device_type, args.boot_timeout),
                             ("Example", "a.b_c-9", "iPhone 18", 25))
            args = session.parse_args(["--boot-timeout", "5", "start", *FLAGS, "--device-type", "iPhone 19"])
            self.assertEqual((args.name, args.slug, args.device_type, args.boot_timeout),
                             (NAME, "example-app", "iPhone 19", 5))

    def test_invalid_settings_fail_before_touching_a_device(self):
        invalid = [["start"], [*FLAGS, "finish"], [*FLAGS, "start", "unexpected"],
                   ["--name", "  ", "--slug", "app", "start"]]
        invalid.extend([*FLAGS, "start", "--boot-timeout", value] for value in ("0", "-1", "soon"))
        invalid.extend(["start", "--name", NAME, "--slug", value]
                       for value in ("", "..", ".example", "-app", "_app", "Example", "a/b", "a b", "a\n", "a$"))
        with patch.object(session, "devices") as listing, redirect_stderr(io.StringIO()):
            for argv in invalid:
                with self.subTest(argv), self.assertRaises(SystemExit) as failure:
                    session.main(argv)
                self.assertEqual(failure.exception.code, 2)
            listing.assert_not_called()

    def test_start_respects_the_boot_timeout(self):
        _, calls, _, _, _ = self.run_start(["Shutdown"], flags=["--boot-timeout", "17"])
        self.assertEqual(calls, [BOOT, call(["xcrun", "simctl", "bootstatus", "owned", "-b"], check=True, timeout=17)])

    def test_start_preserves_a_device_still_in_use(self):
        _, calls, _, _, _ = self.run_start(["Booted"], processes="1 0 xcodebuild -destination id=owned", raises=RuntimeError)
        self.assertEqual(calls, [])

    def test_create_uses_the_custom_device_type(self):
        types = [{"name": "iPhone 17", "identifier": "type.default"},
                 {"name": "iPhone 18", "identifier": "type.requested"}]
        runtimes = [{"identifier": IOS_27, "isAvailable": True, "supportedDeviceTypes": types}]
        with patch.object(session, "run", return_value=json.dumps({"runtimes": runtimes})), \
                patch.object(session.subprocess, "run") as command:
            session.create(session.parse_args([*FLAGS, "start", "--device-type", "iPhone 18"]))
        command.assert_called_once_with(["xcrun", "simctl", "create", NAME, "type.requested", IOS_27], check=True)

    def test_create_honors_a_supported_tablet_instead_of_substituting_a_phone(self):
        types = [{"name": "iPhone 17", "identifier": "type.phone"},
                 {"name": "iPad mini (A17 Pro)", "identifier": "type.tablet"}]
        runtimes = [{"identifier": IOS_27, "isAvailable": True, "supportedDeviceTypes": types}]
        with patch.object(session, "run", return_value=json.dumps({"runtimes": runtimes})), \
                patch.object(session.subprocess, "run") as command:
            session.create(session.parse_args([*FLAGS, "start", "--device-type", "iPad mini (A17 Pro)"]))
        command.assert_called_once_with(["xcrun", "simctl", "create", NAME, "type.tablet", IOS_27], check=True)

    def test_ios_version_reads_only_general_ios_runtimes(self):
        prefix = "com.apple.CoreSimulator.SimRuntime."
        self.assertEqual(session.ios_version(prefix + "iOS-26-5"), (26, 5))
        self.assertEqual(session.ios_version(prefix + "iOS-27-2-1"), (27, 2, 1))
        for other in ("iOS-27-2-iPhone19-4", "watchOS-26-5", "visionOS-26-0", "iOS-", "iOS-27-", "iOS-27--2"):
            self.assertIsNone(session.ios_version(prefix + other), other)

    def test_detects_targeted_build_and_native_test_descendants(self):
        self.assertTrue(session.active_use("owned", [(1, 0, "xcodebuild -destination id=owned")]))
        self.assertTrue(session.active_use("owned", [(1, 0, "launchd_sim /Devices/owned/data"), (2, 1, "ExampleAppUITests-Runner")]))
        self.assertFalse(session.active_use("owned", [(1, 0, "launchd_sim /Devices/other/data"), (2, 1, "ExampleAppUITests-Runner")]))

    def test_an_open_simulator_app_does_not_keep_the_ci_device_running(self):
        self.assertFalse(session.active_use("owned", [(1, 0, "/Applications/Xcode.app/Contents/Developer/Applications/Simulator.app/Contents/MacOS/Simulator")]))

    def test_only_the_ci_simulator_is_ever_chosen(self):
        snapshot = {
            IOS_27: [
                {"name": "iPhone 17", "udid": "shared", "state": "Shutdown"},
                {"name": "ExampleApp Agent", "udid": "agent", "state": "Shutdown"},
                {"name": NAME + " 2", "udid": "lookalike", "state": "Shutdown"},
                ci_device(udid="older-udid"),
            ],
            IOS_26: [ci_device(udid="old-runtime")],
            "com.apple.CoreSimulator.SimRuntime.iOS-27-2-iPhone19-4": [ci_device(udid="device-only")],
            "com.apple.CoreSimulator.SimRuntime.watchOS-26-5": [ci_device(udid="watch")],
        }
        self.assertEqual([device["udid"] for device in session.ci_devices(snapshot, NAME)], ["older-udid", "old-runtime"])

    def run_start(self, states, outcomes=None, raises=None, stale_lock=None, live_lock=False, processes='', flags=()):
        """Run start() with the CI device reporting each of `states` in turn (the
        last one repeats). Returns the ownership record (None if never written),
        the simctl calls made, the reservation lock's content (None if absent),
        the ownership file's path, and the step outputs."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ownership = root / "example-app-simulator-42-1.json"
            lock = root / "example-app-simulator-owned.lock"
            if stale_lock is not None:
                lock.write_text(stale_lock)
            if live_lock:
                other = root / "example-app-simulator-41-1.json"
                other.write_text("{}")
                lock.write_text(str(other))
            remaining = list(states)

            def listing():
                state = remaining.pop(0) if len(remaining) > 1 else remaining[0]
                return {IOS_27: [{"name": "iPhone 17", "udid": "shared", "state": "Booted"}, ci_device(state)]}

            environment = {"GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": directory, "GITHUB_OUTPUT": str(root / "outputs")}
            with patch.dict(os.environ, environment), patch.object(session, "devices", side_effect=listing), patch.object(session.tempfile, "gettempdir", return_value=directory), patch.object(session.subprocess, "run", side_effect=outcomes) as command, patch.object(session, "run", return_value=processes):
                if raises is None:
                    session.main(["start", *FLAGS, *flags])
                else:
                    with self.assertRaises(raises):
                        session.main(["start", *FLAGS, *flags])
            record = json.loads(ownership.read_text()) if ownership.is_file() else None
            outputs = (root / "outputs").read_text() if (root / "outputs").is_file() else ""
            return record, command.call_args_list, (lock.read_text() if lock.is_file() else None), str(ownership), outputs

    def test_start_reserves_and_boots_the_ci_simulator(self):
        record, calls, lock_target, ownership, outputs = self.run_start(["Shutdown"])
        self.assertEqual(calls, [BOOT, WAIT])
        self.assertEqual(record["udid"], "owned")
        self.assertEqual(record["session"], "42-1")
        self.assertEqual(lock_target, ownership)
        self.assertEqual(outputs, "ownership_file=" + ownership + "\ndestination=platform=iOS Simulator,id=owned\n")

    def test_start_restarts_a_ci_simulator_an_earlier_job_left_running(self):
        # Listings: does it exist, which one, its state, its state after shutdown.
        record, calls, lock_target, ownership, _ = self.run_start(["Booted", "Booted", "Booted", "Shutdown"])
        self.assertEqual(calls, [SHUTDOWN, BOOT, WAIT])
        self.assertEqual(lock_target, ownership)

    def test_start_stops_when_a_leftover_ci_simulator_will_not_shut_down(self):
        record, calls, lock_target, ownership, _ = self.run_start(["Booted"], raises=RuntimeError)
        self.assertEqual(calls, [SHUTDOWN])
        self.assertEqual(lock_target, ownership, "the job still holds the reservation, so its cleanup can try again")

    def test_start_replaces_a_reservation_left_by_a_job_that_is_gone(self):
        for leftover in ("/runner/_work/_temp/example-app-simulator-41-1.json", ""):
            record, calls, lock_target, ownership, _ = self.run_start(["Shutdown"], stale_lock=leftover)
            self.assertEqual(calls, [BOOT, WAIT], leftover)
            self.assertEqual(lock_target, ownership, leftover)

    def test_start_never_takes_the_ci_simulator_from_a_job_that_is_still_running(self):
        record, calls, lock_target, ownership, outputs = self.run_start(["Booted"], raises=RuntimeError, live_lock=True)
        self.assertEqual(calls, [])
        self.assertIsNone(record)
        self.assertEqual(outputs, "", "without outputs the cleanup step leaves the other job's device alone")
        self.assertNotEqual(lock_target, ownership)

    def test_boot_that_never_finishes_still_continues(self):
        outcomes = [None, session.subprocess.TimeoutExpired("bootstatus", session.BOOT_TIMEOUT_SECONDS)]
        record, calls, lock_target, ownership, _ = self.run_start(["Shutdown"], outcomes)
        self.assertEqual(calls, [BOOT, WAIT])
        self.assertEqual(lock_target, ownership, "the reservation must survive a timed-out boot wait so cleanup still shuts the device down")

    def test_failed_boot_keeps_the_reservation_for_cleanup(self):
        record, calls, lock_target, ownership, outputs = self.run_start(["Shutdown"], session.subprocess.CalledProcessError(1, "simctl"), raises=session.subprocess.CalledProcessError)
        self.assertEqual(calls, [BOOT])
        self.assertEqual(lock_target, ownership)
        self.assertIn("ownership_file=" + ownership, outputs)

    def run_create(self, runtimes):
        with patch.object(session, "run", return_value=json.dumps({"runtimes": runtimes})), patch.object(session.subprocess, "run") as command:
            session.create(session.parse_args(['start', *FLAGS]))
        return command

    def test_create_uses_the_newest_general_runtime_and_the_wanted_iphone(self):
        iphones = [
            {"name": "iPhone 18 Pro", "identifier": "type.iphone-18-pro"},
            {"name": "iPhone 17 Pro", "identifier": "type.iphone-17-pro"},
            {"name": "iPhone 17", "identifier": "type.iphone-17"},
            {"name": "iPad mini (A17 Pro)", "identifier": "type.mini-a17"},
        ]
        command = self.run_create([
            {"identifier": IOS_26, "isAvailable": True, "supportedDeviceTypes": iphones},
            {"identifier": IOS_27, "isAvailable": True, "supportedDeviceTypes": iphones},
            {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-28-0", "isAvailable": False, "supportedDeviceTypes": iphones},
            {"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-3-iPhone19-4", "isAvailable": True, "supportedDeviceTypes": iphones},
            {"identifier": "com.apple.CoreSimulator.SimRuntime.watchOS-26-5", "isAvailable": True, "supportedDeviceTypes": []},
        ])
        command.assert_called_once_with(["xcrun", "simctl", "create", "ExampleApp CI", "type.iphone-17", IOS_27], check=True)

    def test_create_falls_back_to_the_newest_iphone_the_runtime_has(self):
        command = self.run_create([{"identifier": IOS_27, "isAvailable": True, "supportedDeviceTypes": [
            {"name": "iPad Pro 11-inch (M4)", "identifier": "type.ipad"},
            {"name": "iPhone 19 Pro", "identifier": "type.iphone-19-pro"},
            {"name": "iPhone 19", "identifier": "type.iphone-19"},
        ]}])
        command.assert_called_once_with(["xcrun", "simctl", "create", "ExampleApp CI", "type.iphone-19-pro", IOS_27], check=True)

    def test_create_fails_without_a_general_ios_runtime_or_an_iphone(self):
        for runtimes in (
            [],
            [{"identifier": "com.apple.CoreSimulator.SimRuntime.iOS-27-2-iPhone19-4", "isAvailable": True, "supportedDeviceTypes": [{"name": "iPhone 19", "identifier": "type.iphone-19"}]}],
            [{"identifier": IOS_27, "isAvailable": True, "supportedDeviceTypes": [{"name": "iPad mini (A17 Pro)", "identifier": "type.mini-a17"}]}],
        ):
            with patch.object(session, "run", return_value=json.dumps({"runtimes": runtimes})), patch.object(session.subprocess, "run") as command:
                with self.assertRaises(RuntimeError):
                    session.create(session.parse_args(['start', *FLAGS]))
            command.assert_not_called()

    def test_start_creates_the_ci_simulator_when_the_mac_has_none(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            before = {IOS_27: [{"name": "iPhone 17", "udid": "shared", "state": "Shutdown"}, {"name": "ExampleApp Agent", "udid": "agent", "state": "Shutdown"}]}
            after = {IOS_27: before[IOS_27] + [ci_device()]}
            runtimes = json.dumps({"runtimes": [{"identifier": IOS_27, "isAvailable": True, "supportedDeviceTypes": [{"name": "iPhone 17", "identifier": "type.iphone-17"}]}]})
            environment = {"GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": directory, "GITHUB_OUTPUT": str(root / "outputs")}
            with patch.dict(os.environ, environment), patch.object(session, "devices", side_effect=[before, after, after]), patch.object(session, "run", return_value=runtimes), patch.object(session.tempfile, "gettempdir", return_value=directory), patch.object(session.subprocess, "run") as command:
                session.main([*FLAGS, "start"])
            self.assertEqual(command.call_args_list, [
                call(["xcrun", "simctl", "create", "ExampleApp CI", "type.iphone-17", IOS_27], check=True),
                BOOT,
                WAIT,
            ])

    def test_start_never_falls_back_to_another_simulator(self):
        snapshot = {IOS_27: [{"name": "iPhone 17", "udid": "shared", "state": "Shutdown"}, {"name": "ExampleApp Agent", "udid": "agent", "state": "Shutdown"}]}
        with tempfile.TemporaryDirectory() as directory:
            environment = {"GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": directory, "GITHUB_OUTPUT": str(Path(directory) / "outputs")}
            with patch.dict(os.environ, environment), patch.object(session, "devices", return_value=snapshot), patch.object(session, "create") as create, patch.object(session.tempfile, "gettempdir", return_value=directory), patch.object(session.subprocess, "run") as command:
                with self.assertRaises(RuntimeError):
                    session.main([*FLAGS, "start"])
            create.assert_called_once_with(session.parse_args(["start", *FLAGS]))
            command.assert_not_called()
            self.assertEqual(sorted(os.listdir(directory)), [])

    def check_cleanup(self, states, processes="", expect_calls=(), expect_lock=False, raises=None):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory) / "example-app-simulator-42-1.json"
            lock = Path(directory) / "example-app-simulator-owned.lock"
            lock.write_text(str(record))
            record.write_text(json.dumps({"udid": "owned", "session": "42-1", "lock": str(lock)}))
            listings = [{IOS_27: [ci_device(state)]} for state in states]
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": directory}), patch.object(session.tempfile, "gettempdir", return_value=directory), patch.object(session, "run", return_value=processes), patch.object(session, "devices", side_effect=listings), patch.object(session.subprocess, "run") as command:
                if raises is None:
                    session.main(["finish", str(record), *FLAGS])
                else:
                    with self.assertRaises(raises):
                        session.main(["finish", str(record), *FLAGS])
                self.assertEqual(command.call_args_list, list(expect_calls))
                self.assertEqual(lock.exists(), expect_lock)

    def test_cleanup_shuts_the_ci_simulator_down_and_verifies_it(self):
        self.check_cleanup(["Booted", "Shutdown"], expect_calls=[SHUTDOWN])

    def test_cleanup_shuts_down_even_when_the_boot_was_never_confirmed(self):
        # A failed or interrupted start can leave the device half started.
        self.check_cleanup(["Booting", "Shutdown"], expect_calls=[SHUTDOWN])

    def test_cleanup_of_a_device_that_is_already_shut_down_only_releases_it(self):
        self.check_cleanup(["Shutdown"])

    def test_cleanup_with_the_simulator_app_open_still_shuts_down(self):
        self.check_cleanup(["Booted", "Shutdown"], processes="7 1 /Applications/Xcode.app/Contents/Developer/Applications/Simulator.app/Contents/MacOS/Simulator", expect_calls=[SHUTDOWN])

    def test_device_still_used_by_a_build_is_left_running_without_a_stale_reservation(self):
        self.check_cleanup(["Booted"], processes="1 0 xcodebuild -destination id=owned")

    def test_cleanup_fails_when_the_device_will_not_shut_down(self):
        self.check_cleanup(["Booted", "Booted"], expect_calls=[SHUTDOWN], expect_lock=True, raises=RuntimeError)

    def test_cleanup_refuses_a_reservation_that_changed_hands(self):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(directory) / "example-app-simulator-42-1.json"
            lock = Path(directory) / "example-app-simulator-owned.lock"
            lock.write_text("/runner/_work/_temp/example-app-simulator-43-1.json")
            record.write_text(json.dumps({"udid": "owned", "session": "42-1", "lock": str(lock)}))
            with patch.dict(os.environ, {"GITHUB_RUN_ID": "42", "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": directory}), patch.object(session.tempfile, "gettempdir", return_value=directory), patch.object(session.subprocess, "run") as command:
                with self.assertRaises(RuntimeError):
                    session.main(["finish", str(record), *FLAGS])
                with patch.dict(os.environ, {"GITHUB_RUN_ID": "43"}), self.assertRaises(RuntimeError):
                    session.main(["finish", str(record), *FLAGS])
            command.assert_not_called()
            self.assertTrue(lock.exists())

    def test_cleanup_without_a_reservation_does_nothing(self):
        with patch.object(session.subprocess, "run") as command, patch.object(session, "devices") as listing:
            session.main([*FLAGS, "finish", ""])
            session.main([*FLAGS, "finish", "/nonexistent/example-app-simulator-42-1.json"])
        command.assert_not_called()
        listing.assert_not_called()


if __name__ == "__main__":
    unittest.main()
