#!/usr/bin/env python3
"""Reserve, boot and shut down the caller's dedicated iOS simulator."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile

DEVICE_TYPE = "iPhone 17"
BOOT_TIMEOUT_SECONDS = 300


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("start", "finish"))
    parser.add_argument("ownership_file", nargs="?")
    parser.add_argument("--name", default=os.environ.get("IOS_SIMULATOR_NAME", ""))
    parser.add_argument("--slug", default=os.environ.get("IOS_SIMULATOR_SLUG", ""))
    parser.add_argument("--device-type", default=os.environ.get("IOS_SIMULATOR_DEVICE_TYPE") or DEVICE_TYPE)
    parser.add_argument("--boot-timeout", type=int,
                        default=os.environ.get("IOS_SIMULATOR_BOOT_TIMEOUT_SECONDS") or BOOT_TIMEOUT_SECONDS)
    args = parser.parse_intermixed_args(argv)
    if not args.name.strip():
        parser.error("--name must be non-empty")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", args.slug):
        parser.error("--slug must match ^[a-z0-9][a-z0-9._-]*$")
    if args.boot_timeout <= 0:
        parser.error("--boot-timeout must be a positive number of seconds")
    if (args.action == "finish") != (args.ownership_file is not None):
        parser.error("expected start or finish <ownership_file>")
    return args


def run(*args):
    return subprocess.check_output(args, text=True)


def devices():
    return json.loads(run("xcrun", "simctl", "list", "devices", "available", "--json"))["devices"]


def active_use(udid, rows):
    """Whether a build or test is still running against the device. An open
    Simulator app does not count: nobody uses CI's simulator by hand."""
    simulator_roots = {pid for pid, _, command in rows
                       if "launchd_sim" in command and "/" + udid + "/" in command}
    descendants = set(simulator_roots)
    while True:
        children = {pid for pid, parent, _ in rows if parent in descendants}
        expanded = descendants | children
        if expanded == descendants:
            break
        descendants = expanded
    for pid, _, command in rows:
        if "xcodebuild" in command and udid in command:
            return True
        if pid in descendants and any(name in command.lower() for name in ("xctest", "xctrunner", "uitests-runner")):
            return True
    return False


def ios_version(runtime):
    """The version of a general iOS runtime, like (26, 5) for "...iOS-26-5", or
    None for anything else. Xcode also installs runtimes built for one new
    device ("...iOS-27-2-iPhone19-4"), which cannot hold other device types,
    so CI never uses or creates simulators on them."""
    _, separator, version = runtime.rpartition(".iOS-")
    parts = version.split("-")
    if not separator or not all(part.isdecimal() for part in parts):
        return None
    return tuple(map(int, parts))


def ci_devices(snapshot, name):
    """CI's simulators in a device snapshot, newest iOS first. Normally one."""
    found = [(ios_version(runtime), device["udid"], device)
             for runtime, group in snapshot.items() if ios_version(runtime) is not None
             for device in group if device["name"] == name]
    return [device for _, _, device in sorted(found, key=lambda entry: entry[:2], reverse=True)]


def state_of(udid, name):
    for device in ci_devices(devices(), name):
        if device["udid"] == udid:
            return device["state"]
    raise RuntimeError("The reserved simulator is missing or was renamed: " + udid)


def in_use(udid):
    rows = []
    for line in run("ps", "-A", "-o", "pid=,ppid=,command=").splitlines():
        fields = line.strip().split(None, 2)
        if len(fields) == 3:
            rows.append((int(fields[0]), int(fields[1]), fields[2]))
    return active_use(udid, rows)


def create(args):
    """Create CI's simulator on the newest installed general iOS runtime. It
    stays on that runtime; to move CI to a newer iOS, delete the simulator and
    the next run creates it again."""
    runtimes = json.loads(run("xcrun", "simctl", "list", "runtimes", "--json"))["runtimes"]
    available = [runtime for runtime in runtimes
                 if runtime.get("isAvailable") and ios_version(runtime["identifier"]) is not None]
    if not available:
        raise RuntimeError("No general iOS simulator runtime is installed (device-specific runtimes are skipped)")
    newest = max(available, key=lambda runtime: ios_version(runtime["identifier"]))
    supported = newest.get("supportedDeviceTypes", [])
    device_type = next((item for item in supported if item["name"] == args.device_type), None)
    if device_type is None and args.device_type.startswith("iPhone"):
        # simctl lists the newest available iPhone first.
        device_type = next((item for item in supported if item["name"].startswith("iPhone")), None)
    if device_type is None:
        raise RuntimeError("No compatible device type for " + args.device_type + " on " + newest["identifier"])
    subprocess.run(["xcrun", "simctl", "create", args.name, device_type["identifier"], newest["identifier"]], check=True)
    print("Created simulator " + args.name + " (" + device_type["name"] + ") on " + newest["identifier"], flush=True)


def lock_path(slug, udid):
    return Path(tempfile.gettempdir()) / f"{slug}-simulator-{udid}.lock"


def ownership_path(slug):
    session = os.environ["GITHUB_RUN_ID"] + "-" + os.environ["GITHUB_RUN_ATTEMPT"]
    return session, Path(os.environ["RUNNER_TEMP"]) / f"{slug}-simulator-{session}.json"


def reserve(args, udid, ownership_file):
    """Take the reservation for the device and return its lock file. The lock
    names the ownership file of the job that holds it. The runner empties
    RUNNER_TEMP between jobs, so a lock whose ownership file is gone was left
    by a job that ended without cleaning up, and is replaced. A lock whose
    ownership file still exists belongs to a job that is running now."""
    lock = lock_path(args.slug, udid)
    for _ in range(2):
        try:
            with lock.open("x") as handle:
                handle.write(str(ownership_file))
            return lock
        except FileExistsError:
            try:
                holder = lock.read_text().strip()
            except FileNotFoundError:
                continue
            if holder and Path(holder).is_file():
                raise RuntimeError("The " + args.name + " simulator is reserved by a job that is still running: " + holder)
            print("::warning::Replacing a simulator reservation left by a job that is gone: "
                  + (holder or "no owner recorded"), flush=True)
            lock.unlink(missing_ok=True)
    raise RuntimeError("Could not reserve the " + args.name + " simulator")


def start(args):
    if not ci_devices(devices(), args.name):
        create(args)
    found = ci_devices(devices(), args.name)
    if not found:
        raise RuntimeError("No available simulator is named " + args.name)
    udid = found[0]["udid"]
    session, ownership_file = ownership_path(args.slug)
    lock = reserve(args, udid, ownership_file)
    ownership_file.write_text(json.dumps({"udid": udid, "session": session, "lock": str(lock)}))
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write("ownership_file=" + str(ownership_file) + "\n")
        output.write("destination=platform=iOS Simulator,id=" + udid + "\n")
    # An earlier job that ended without its cleanup leaves the device running.
    # Start every job from a fresh boot.
    if state_of(udid, args.name) != "Shutdown":
        if in_use(udid):
            raise RuntimeError("A build or test is still using the simulator: " + udid)
        print("::warning::The " + args.name + " simulator was left running by an earlier job; restarting it", flush=True)
        subprocess.run(["xcrun", "simctl", "shutdown", udid], check=True)
        if state_of(udid, args.name) != "Shutdown":
            raise RuntimeError("Simulator did not reach Shutdown: " + udid)
    subprocess.run(["xcrun", "simctl", "boot", udid], check=True)
    # `boot` returns before the device is usable. Wait for the boot to finish,
    # so the tests do not start on a device that is still starting up on a
    # loaded Mac. A wait that outlasts the cap is reported and the job goes on:
    # xcodebuild has its own readiness wait, and a slow boot must not fail the
    # job before it starts. The device is reserved either way, so cleanup still
    # shuts it down.
    try:
        subprocess.run(["xcrun", "simctl", "bootstatus", udid, "-b"], check=True, timeout=args.boot_timeout)
    except subprocess.TimeoutExpired:
        print("::warning::Simulator " + udid + " did not finish booting within "
              + str(args.boot_timeout) + "s; continuing and leaving the wait to xcodebuild", flush=True)
    print("Booted " + args.name + " for this job: " + udid, flush=True)


def finish(args):
    path = args.ownership_file
    if not path or not Path(path).is_file():
        print("No simulator was reserved by this job")
        return
    expected, ownership_file = ownership_path(args.slug)
    if Path(path) != ownership_file:
        raise RuntimeError("Unexpected simulator ownership file for this run")
    record = json.loads(ownership_file.read_text())
    if record["session"] != expected:
        raise RuntimeError("Simulator ownership belongs to a different run")
    udid = record["udid"]
    lock = lock_path(args.slug, udid)
    if record["lock"] != str(lock) or not lock.is_file() or lock.read_text() != str(ownership_file):
        raise RuntimeError("Simulator reservation ownership changed; preserving device")
    if in_use(udid):
        print("::warning::Leaving the simulator running because a build or test still uses it: " + udid)
        # The next job restarts the device; do not leave a reservation behind.
        lock.unlink()
        return
    if state_of(udid, args.name) != "Shutdown":
        subprocess.run(["xcrun", "simctl", "shutdown", udid], check=True)
        if state_of(udid, args.name) != "Shutdown":
            raise RuntimeError("Simulator did not reach Shutdown: " + udid)
    print("Verified " + args.name + " is Shutdown: " + udid)
    lock.unlink()


def main(argv=None):
    args = parse_args(argv)
    if args.action == "start":
        start(args)
    else:
        finish(args)


if __name__ == "__main__":
    main()
