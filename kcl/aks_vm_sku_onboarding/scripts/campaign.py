"""Live, opt-in AzureCLI@2 entry point. Never accept a work item as policy."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from uuid import uuid4
import json
import os
import re
import shutil
import signal
import subprocess
import time

import board
import live_cluster
import live_phases
import live_plan


ERRORS = (ValueError, RuntimeError, KeyError, TypeError, OSError, subprocess.SubprocessError)
STOP = Event()


class ConfigurationError(ValueError):
    """Safe to display: never include a variable value."""


def settings(query, reviewer, env):
    def value(key):
        text = env.get(key, "").strip()
        return "" if "$(" in text else text

    def guid(key):
        try:
            return board.guid(value(key))
        except ValueError as exc:
            raise ConfigurationError(f"Expected a GUID for {key}") from exc

    required = ("AKS_VM_LIVE", "AKS_VM_ALLOWED_SCOPES", "AKS_VM_MAX_CORES",
                "AKS_VM_ADMIN_GROUP", "AKS_VM_TENANT", "AKS_VM_LOCK_ACCOUNT",
                "AKS_VERSION", "AKS_SYSTEM_SKUS", "AKS_CONTROL_SKUS", "AKS_QUERY_SCOPE")
    missing = [key for key in required if not value(key)]
    images = {arch: value("AKS_VM_PROBE_" + arch.upper()) for arch in ("x64", "arm64")
              if value("AKS_VM_PROBE_" + arch.upper())}
    if not images:
        missing.append("AKS_VM_PROBE_X64 or AKS_VM_PROBE_ARM64")
    if missing:
        raise ConfigurationError("Missing live settings: " + ", ".join(missing))
    if value("AKS_VM_LIVE").lower() != "true":
        raise ConfigurationError("Live allocation disabled by AKS_VM_LIVE")
    if board.guid(query) != guid("AKS_QUERY_SCOPE"):
        raise ConfigurationError("Live adoQueryId must match the KCL query")
    if value("CONFIGURED_BOARDS_REVIEWER_ID") and board.guid(reviewer) != guid("CONFIGURED_BOARDS_REVIEWER_ID"):
        raise ConfigurationError("Reviewer differs from AKS_VM_BOARDS_REVIEWER_ID")
    scopes = {}
    for entry in value("AKS_VM_ALLOWED_SCOPES").split():
        sub, _, region = entry.partition(":")
        try:
            sub = board.guid(sub)
        except ValueError as exc:
            raise ConfigurationError("Invalid subscription in AKS_VM_ALLOWED_SCOPES") from exc
        if not re.fullmatch("[a-z][a-z0-9]*", region):
            raise ConfigurationError("Expected subscription:region in AKS_VM_ALLOWED_SCOPES")
        scopes.setdefault(sub, []).append(region)
    if not re.fullmatch("[1-9][0-9]{0,8}", value("AKS_VM_MAX_CORES")):
        raise ConfigurationError("AKS_VM_MAX_CORES must be a positive integer")
    if not re.fullmatch("[a-z0-9]{3,24}", value("AKS_VM_LOCK_ACCOUNT")):
        raise ConfigurationError("Invalid AKS_VM_LOCK_ACCOUNT")
    for arch, image in images.items():
        if not re.fullmatch(r"[a-z0-9.-]+/[a-z0-9._/-]+@sha256:[a-f0-9]{64}", image):
            raise ConfigurationError(f"Expected a pinned image for AKS_VM_PROBE_{arch.upper()}")
    return dict(subscriptions=scopes, tenant=guid("AKS_VM_TENANT"),
                adminGroup=guid("AKS_VM_ADMIN_GROUP"), maxCores=int(value("AKS_VM_MAX_CORES")),
                lockAccount=value("AKS_VM_LOCK_ACCOUNT"), images=images,
                systems=value("AKS_SYSTEM_SKUS").split(), controls=value("AKS_CONTROL_SKUS").split(),
                version=value("AKS_VERSION"))


def command(args, deadline, stdin=None, cleanup=False):
    def remaining():
        if not cleanup and STOP.is_set():
            raise InterruptedError("cancelled")
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("command deadline")
        return left

    remaining()
    with subprocess.Popen(args, start_new_session=True, text=True, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            while True:
                try:
                    out, err = proc.communicate(stdin, timeout=min(2, remaining()))
                    break
                except subprocess.TimeoutExpired:
                    stdin = None
            remaining()
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, args[0], stderr=err)
            return out
        finally:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()


class Lease:
    def __init__(self, policy):
        self.id = str(uuid4())
        self.account = policy["lockAccount"]
        if not re.fullmatch("[a-z0-9]{3,24}", self.account):
            raise ValueError("invalid lock account")
        self.pending = False

    def call(self, action):
        flag = "--proposed-lease-id" if action == "acquire" else "--lease-id"
        command(["az", "storage", "blob", "lease", action, "--account-name", self.account,
                 "-c", "aks-sku-locks", "-b", "campaign", "--auth-mode", "login",
                 flag, self.id, "--only-show-errors", "-o", "none"],
                time.monotonic() + 60, cleanup=action != "acquire")

    def __enter__(self):
        self.call("acquire")  # Infinite lease survives loss of the worker.
        return self

    def __exit__(self, *exc):
        if self.pending:
            print("Cleanup uncertain: lease retained; reconcile before manual release.", flush=True)
        else:
            self.call("release")


def snapshot(item, reviewer, rev=None):
    row, comments = board.item_snapshot(item)
    if (board.classify(row, comments, reviewer)["status"] != "candidate"
            or (rev is not None and row["rev"] != rev)):
        raise ValueError("item changed or no longer eligible")
    request, status = board.parse_test_block(row["fields"]["System.Description"])
    if status != "candidate":
        raise ValueError("outside window")
    return row["rev"], request


class Arm:
    def __init__(self, role, plan, policy, directory, evidence, guard, lease):
        self.role, self.guard, self.lease = role, guard, lease
        self.sub, self.region, self.size = plan["subscription"], plan["region"], plan[role]
        self.system, self.arch, self.version = plan["system"], plan["arch"], plan["version"]
        self.admin_group, self.tenant = board.guid(policy["adminGroup"]), plan["tenant"]
        if self.arch not in policy["images"]:
            raise ConfigurationError(f"Missing AKS_VM_PROBE_{self.arch.upper()}")
        self.image = policy["images"][self.arch]
        uid = uuid4()
        self.run, self.cluster = str(uid), "probe-" + uid.hex[:16]
        self.rg = "sku-probe-" + self.run
        self.managed = self.rg + "-nodes"
        self.cluster_id = (f"/subscriptions/{self.sub}/resourceGroups/{self.rg}"
                           f"/providers/Microsoft.ContainerService/managedClusters/{self.cluster}")
        self.config = str(Path(directory) / role)
        self.log = evidence / (self.run + ".jsonl")
        self.round = 0
        self.cleanup = False
        self.closed = False
        self.uncertain = False

    def record(self, name, data):
        with self.log.open("a", encoding="utf-8") as out:
            print(json.dumps(dict(event=name, round=self.round, role=self.role,
                                  timestamp=time.time(), data=data), allow_nan=False), file=out)

    def check(self):
        if not self.cleanup and (STOP.is_set() or self.abort.is_set()):
            raise InterruptedError("pair stopped")
        if time.monotonic() >= self.deadline:
            raise TimeoutError("deadline")

    def sleep(self, seconds):
        self.check()
        wait = time.sleep if self.cleanup else STOP.wait
        wait(max(0, min(seconds, self.deadline - time.monotonic())))
        self.check()

    def cmd(self, *args, write=False, stdin=None):
        self.check()
        if write:
            self.lease.call("renew")
            if not self.cleanup:
                self.guard()
            self.check()
        end = min(self.deadline, time.monotonic() + (2400 if write else 180))
        try:
            return command(args, end, stdin, self.cleanup)
        except (OSError, subprocess.SubprocessError) as exc:
            if write:
                self.uncertain = True
                self.record("unconfirmed-write", {"tool": args[0], "error": type(exc).__name__})
            raise

    def az(self, *args, write=False):
        raw = self.cmd("az", *args, "--subscription", self.sub, "--only-show-errors",
                       "-o", "json", write=write)
        return json.loads(raw, object_pairs_hook=board.unique_object) if raw.strip() else None

    def k(self, *args, **kwargs):
        return self.cmd("kubectl", "--kubeconfig", self.config, *args, **kwargs)


def both(arms, phase, end, cleanup=False):
    abort = Event()
    for a in arms:
        a.cleanup, a.deadline, a.abort = cleanup, end, abort

    def worker(a):
        a.check()
        if phase == "deploy":
            result = live_cluster.deploy(a)
        elif phase == "close":
            result = live_cluster.close(a)
        else:
            result = live_phases.step(a, phase)
        a.check()
        a.record("completed-" + phase, result)
        if phase == "close":
            a.closed = True
        return result

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {pool.submit(worker, a): a for a in arms}
        errors = []
        for f in as_completed(futures):
            a = futures[f]
            if f.exception() is not None:
                abort.set()
                errors.append(f.exception())
                a.record("failed-" + phase, type(f.exception()).__name__)
            else:
                print(json.dumps(dict(role=a.role, round=a.round, phase=phase,
                                      result=f.result())), flush=True)
        if errors:
            raise errors[0]


def rounds(arms, preflight, cutoff):
    try:
        both(arms, "deploy", min(cutoff, time.monotonic() + 3600))
        for number in range(1, 4):
            if number > 1:
                STOP.wait(120)
            end = min(cutoff, time.monotonic() + 4 * 3600)
            if STOP.is_set() or time.monotonic() >= end:
                raise InterruptedError("campaign stopped")
            preflight()
            for a in arms:
                a.round = number
                a.probe_index = 0
                a.probe_ns = "sku-probe-" + a.run
                a.probe_ns_uid = a.probe_vmss = None
            try:
                for phase in live_phases.PHASES:
                    limit = 1200 if phase.startswith("pod_") else 3600
                    both(arms, phase, min(end, time.monotonic() + limit))
            finally:
                both(arms, "teardown", time.monotonic() + 3000, cleanup=True)
    finally:
        both(arms, "close", time.monotonic() + 2500, cleanup=True)
        if any(a.uncertain for a in arms):
            raise RuntimeError("write outcome requires independent reconciliation")


def family_run(item, reviewer, rev, request, family, policy, lease, evidence, cutoff):
    sub = request["subscription"]
    if sub not in policy["subscriptions"]:
        raise ValueError("unapproved subscription")
    if "scheduledWindow" in request:
        end = datetime.fromisoformat(request["scheduledWindow"]["end"].replace("Z", "+00:00"))
        cutoff = min(cutoff, time.monotonic() + end.timestamp() - time.time())

    def az(*args):
        return json.loads(command(["az", *args, "--subscription", sub, "--only-show-errors",
                                   "-o", "json"], min(cutoff, time.monotonic() + 180)),
                          object_pairs_hook=board.unique_object)

    def guard():
        snapshot(item, reviewer, rev)

    guard()
    groups = az("group", "list")
    if not isinstance(groups, list) or any(g["name"].lower().startswith("sku-probe-")
                                           or "skuRun" in (g.get("tags") or {}) for g in groups):
        raise RuntimeError("unreconciled inventory")
    plan = live_plan.select(az, request, family, policy)
    with TemporaryDirectory() as directory:
        arms = [Arm(role, plan, policy, directory, evidence, guard, lease)
                for role in ("target", "control")]
        for a in arms:
            a.record("plan", dict(item=item, revision=rev, plan=plan))
        print(json.dumps(dict(item=item, family=family, groups=[a.rg for a in arms],
                              region=plan["region"], target=plan["target"], control=plan["control"])),
              flush=True)
        lease.pending = True
        try:
            rounds(arms, lambda: live_plan.recheck(az, request, plan), cutoff)
        finally:
            if all(a.closed and not a.uncertain for a in arms):
                lease.pending = False


def run(query, reviewer):
    os.umask(0o077)
    os.environ["AZURE_EXTENSION_USE_DYNAMIC_INSTALL"] = "no"
    policy = settings(query, reviewer, os.environ)
    reviewer = board.verify_reviewer(reviewer)
    for tool in ("kubectl", "kubelogin", "ssh-keygen"):
        if not shutil.which(tool):
            raise ConfigurationError(f"Agent missing {tool}")
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: STOP.set())
    evidence = Path(os.environ["AKS_SKU_EVIDENCE"])
    evidence.mkdir(mode=0o700)
    print("##vso[task.setvariable variable=SkuEvidenceReady]true", flush=True)
    cutoff = time.monotonic() + 21 * 3600
    failed = False
    with Lease(policy) as lease:
        for row in board.inspect_query(query, reviewer)["items"]:
            item = row["item"]
            if row["status"] != "candidate":
                print(json.dumps(row), flush=True)
                failed |= row["status"] in ("blocked", "reconcile")
                continue
            rev, request = snapshot(item, reviewer)
            for family in request["skuFamilies"]:
                if STOP.is_set() or time.monotonic() >= cutoff:
                    raise InterruptedError("campaign stopped")
                try:
                    family_run(item, reviewer, rev, request, family, policy, lease, evidence, cutoff)
                except ConfigurationError:
                    raise
                except ERRORS as exc:
                    failed = True
                    print(json.dumps(dict(item=item, family=family, error=type(exc).__name__,
                                          cleanupPending=lease.pending)), flush=True)
                    if lease.pending:
                        raise
    if failed or STOP.is_set():
        raise RuntimeError("campaign incomplete")
