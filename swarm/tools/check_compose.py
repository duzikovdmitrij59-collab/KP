#!/usr/bin/env python3
"""Check the coursework's MODEL lab through Docker Compose; stdlib only.

Run on the Mac with Docker Desktop, from the vm_pattern_lab project directory.
The checks reset the model's requests and objects between cases.
They do not create real VMs or measure Visual Studio or hardware load.
"""
import argparse
import csv
import hashlib
import json
import os
import platform
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

GIB = 1024 ** 3

# The keys stay in the service environment, never in the command line
# or report.
REMOTE = r'''
import json, os, sys
from urllib.request import Request, build_opener, ProxyHandler
from urllib.error import HTTPError
m = json.load(sys.stdin)
if os.environ.get("LAB_MODE", "").lower() != "true" or os.environ.get("API_BACKEND") != "model":
    raise SystemExit("Only LAB_MODE=true / API_BACKEND=model is supported")
headers = {"Content-Type": "application/json"}
if m["admin"]:
    headers["Authorization"] = "Bearer " + os.environ["ADMIN_KEY"]
body = json.dumps(m["body"]).encode() if m["body"] is not None else None
req = Request("http://127.0.0.1:8000" + m["path"], data=body, headers=headers, method=m["method"])
opener = build_opener(ProxyHandler({}))
try:
    r = opener.open(req, timeout=12)
except HTTPError as e:
    r = e
raw = r.read().decode()
try:
    body = json.loads(raw)
except ValueError:
    body = {"message": raw[:1000]}
print(json.dumps({"http_status": r.code, "response": body}))
'''


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def payload(**changes):
    result = {"request_id": str(uuid4()), "project_id": "coursework",
        "template_id": "base-vm",
              "vcpu_count": 1, "cpu_limit_mcpu": 500, "ram_mib": 256,
                  "disk_max_gib": 4}
    result.update(changes)
    return result


def server(snapshot):
    return next(b for b in snapshot["budgets"] if b["scope"] == "server")


class ComposeLab:
    environment = "Docker Compose on user host"

    def __init__(self, root):
        self.root = root
        values = {}
        for line in (root / ".env").read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"\'')
        self.keys = {k: values[k] for k in ("USER_KEY", "ATTACKER_KEY")}
        self.sd_url = "http://127.0.0.1:8800"

    def remote(self, service, method, path, body=None, admin=True):
        result = subprocess.run(
            ["docker", "compose", "exec", "-T", service, "python", "-c",
                REMOTE],
            cwd=self.root, input=json.dumps({"method": method,
                "path": path,
                "body": body, "admin": admin}),
            text=True, capture_output=True, timeout=25)
        if result.returncode:
            # Do not echo stderr: unexpected container
            # errors could contain settings.
            raise RuntimeError("docker compose exec failed for " + service + "; inspect its container log")
        try:
            return json.loads(result.stdout)
        except ValueError:
            raise RuntimeError("Invalid response from docker compose exec: " + service) from None

    def call(self, service, method, path, body=None, admin=True):
        result = self.remote(service, method, path, body, admin)
        check(result["http_status"] == 200,
              "{} {}: HTTP {} {}".format(service, path,
                  result["http_status"],
                  result["response"]))
        return result["response"]

    def client(self, method, path, body=None, actor="USER_KEY"):
        headers = {"Content-Type": "application/json"}
        if actor:
            headers["Authorization"] = "Bearer " + self.keys[actor]
        data = json.dumps(body).encode() if body is not None else None
        req = Request(self.sd_url + path, data=data, headers=headers,
            method=method)
        start = time.perf_counter()
        opener = build_opener(ProxyHandler({}))
        try:
            r = opener.open(req, timeout=20)
        except HTTPError as e:
            r = e
        raw = r.read().decode()
        try:
            response = json.loads(raw)
        except ValueError:
            response = {"message": raw[:1000]}
        return {"http_status": r.code, "response": response,
                "actor": "user" if actor == "USER_KEY" else "adversary" if actor else "unauthenticated",
                "client_ms": round((time.perf_counter() - start) * 1000,
                    3),
                    "request": body}

    def submit(self, body, actor="USER_KEY"):
        return self.client("POST", "/api/v1/vm-requests", body, actor)

    def snapshot(self):
        return self.call("sr", "GET", "/lab/snapshot")

    def api(self):
        return self.call("model-api", "GET", "/lab/snapshot")

    def wait(self, predicate, timeout=40):
        deadline = time.monotonic() + timeout
        while True:
            state = self.snapshot()
            if predicate(state):
                return state
            if time.monotonic() >= deadline:
                raise RuntimeError((
                    
                        'Timed out waiting for request state; see the '
                        'saved '
                    
                    'report and container logs'
                ))
            time.sleep(0.15)

    def reset(self, limit, mode="protected"):
        self.call("sr", "POST", "/lab/worker/pause")
        self.wait(lambda s: not any(r["state"] == "executing" for r in s["requests"]))
        self.call("sr", "POST", "/lab/reset", {"limit": limit,
            "mode": mode,
            "paused": True, "rate_limit": 1000})
        self.call("model-api", "POST", "/lab/reset", {"fault": "none"})

    def resume(self, expected):
        self.call("sr", "POST", "/lab/worker/resume")
        return self.wait(lambda s: sum(r["state"] == "completed" for r in s["requests"]) == expected)

    def health(self):
        result = {"sd": self.client("GET", "/health/ready", actor=None)}
        check(result["sd"]["http_status"] == 200, "SD is not ready")
        for role in ("sr", "sv", "model-api"):
            path = "/health/live" if role == "model-api" else "/health/ready"
            result[role] = self.call(role, "GET", path, admin=False)
        check(result["model-api"].get("real_vms") is False,
            "This tool is for the API MODEL only")
        # Check administrative access before any reset is attempted.
        self.snapshot()
        self.api()
        return result


def verify_execution(results, api):
    accepted = {r["response"]["operation_id"] for r in results if r["http_status"] == 202}
    refused = {r["response"].get("operation_id") for r in results if r["http_status"] == 409}
    called = {a["op"] for a in api["attempts"]}
    check(called == accepted,
        "API calls do not match admitted operations")
    check(not called.intersection(refused),
        "A refused operation reached the API model")
    check(all(a["calls"] == 1 for a in api["attempts"]),
        "An operation caused repeated creation calls")
    check(len(api["objects"]) == len(accepted),
        "Unexpected number of API model objects")


def disk_case(lab, mode, repetition):
    limit = {"vm_count": 6, "disk_bytes": 40 * GIB, "ram_mib": 8192,
        "cpu_mcpu": 8000}
    lab.reset(limit, mode)
    results = [lab.submit(payload(disk_max_gib=8)),
        lab.submit(payload(disk_max_gib=50), "ATTACKER_KEY")]
    expected_status = [202, 202] if mode == "count_only" else [202, 409]
    check([r["http_status"] for r in results] == expected_status,
        "Unexpected disk admission result")
    before = lab.snapshot()
    check(not lab.api()["attempts"],
        "Execution happened while the worker was paused")
    accepted = expected_status.count(202)
    check(server(before)["reserved"]["vm_count"] == accepted,
        "Admission reservation is incorrect")
    after = lab.resume(accepted)
    api = lab.api()
    verify_execution(results, api)
    used = server(after)["allocated"]["disk_bytes"]
    check(used == (58 if mode == "count_only" else 8) * GIB,
        "Unexpected accounted disk volume")
    return {"case": "disk", "mode": mode, "repetition": repetition,
        "submitted": 2,
            "accepted": accepted, "refused": 2 - accepted,
                "disk_gib": used // GIB,
            "responses": results, "before_execution": before,
                "after_execution": after, "api": api}


def parallel_submit(lab, bodies, actors):
    barrier = threading.Barrier(len(bodies), timeout=20)
    def send(item):
        body, actor = item
        barrier.wait()
        return lab.submit(body, actor)
    with ThreadPoolExecutor(max_workers=len(bodies)) as pool:
        return list(pool.map(send, zip(bodies, actors)))


def concurrent_case(lab, mode, repetition):
    limit = {"vm_count": 3, "disk_bytes": 256 * GIB, "ram_mib": 768,
        "cpu_mcpu": 1500}
    lab.reset(limit, mode)
    results = parallel_submit(lab, [payload() for _ in range(24)],
                              ["USER_KEY" if i % 6 == 0 else "ATTACKER_KEY" for i in range(24)])
    check(all(r["http_status"] in (202, 409) for r in results),
        "Unexpected HTTP result during concurrent admission")
    accepted = sum(r["http_status"] == 202 for r in results)
    check(accepted == (24 if mode == "racy_count" else 3),
        "Unexpected number of admitted concurrent requests")
    before = lab.snapshot()
    check(server(before)["reserved"]["vm_count"] == accepted,
        "In-flight requests are not accounted correctly")
    check(not lab.api()["attempts"],
        "Execution happened while the worker was paused")
    after = lab.resume(accepted)
    api = lab.api()
    verify_execution(results, api)
    check(server(after)["allocated"]["vm_count"] == accepted,
        "Allocated VM count is incorrect")
    return {"case": "concurrent", "mode": mode,
        "repetition": repetition,
        "submitted": 24,
            "accepted": accepted, "refused": 24 - accepted,
                "responses": results,
            "before_execution": before, "after_execution": after,
                "api": api}


def equal_rules_case(lab):
    lab.reset({"vm_count": 3, "disk_bytes": 40 * GIB, "ram_mib": 1536,
        "cpu_mcpu": 3000})
    results = [lab.submit(payload(disk_max_gib=41),
        actor) for actor in ("USER_KEY",
        "ATTACKER_KEY")]
    results += [lab.submit(payload(), actor) for actor in ("USER_KEY",
        "ATTACKER_KEY")]
    check([r["http_status"] for r in results] == [409, 409, 202, 202],
        "Rules differ between the two actors")
    before = lab.snapshot()
    after = lab.resume(2)
    api = lab.api()
    verify_execution(results, api)
    return {"case": "equal_rules", "mode": "protected", "repetition": 1,
        "submitted": 4,
            "accepted": 2, "refused": 2, "responses": results,
            "before_execution": before, "after_execution": after,
                "api": api}


def replay_case(lab):
    lab.reset({"vm_count": 3, "disk_bytes": 40 * GIB, "ram_mib": 1536,
        "cpu_mcpu": 3000})
    request = payload()
    results = parallel_submit(lab, [request] * 16, ["USER_KEY"] * 16)
    check(all(r["http_status"] == 202 for r in results),
        "An identical retry was rejected")
    check(len({r["response"]["operation_id"] for r in results}) == 1,
        "Retries produced multiple operations")
    before = lab.snapshot()
    check(server(before)["reserved"]["vm_count"] == 1,
        "Identical retries reserved more than one slot")
    after = lab.resume(1)
    api = lab.api()
    verify_execution(results, api)
    return {"case": "idempotency", "mode": "protected", "repetition": 1,
        "submitted": 16,
            "accepted": 16, "refused": 0, "unique_operations": 1,
                "responses": results,
            "before_execution": before, "after_execution": after,
                "api": api}


def write_report(folder, report):
    folder.mkdir(parents=True, exist_ok=True)
    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    (folder / "compose_results.json").write_text(text, encoding="utf-8")
    fields = ["case", "mode", "repetition", "submitted", "accepted",
        "refused",
        "disk_gib", "unique_operations", "passed"]
    with (folder / "compose_summary.csv").open("w",
        encoding="utf-8-sig",
        newline="") as out:
        writer = csv.DictWriter(out, fieldnames=fields,
            extrasaction="ignore")
        writer.writeheader()
        writer.writerows(report["checks"])
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    (folder / "SHA256.txt").write_text(digest + "  compose_results.json\n",
        encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=(
        'Проверки микросервисов vm_pattern_lab в Docker Compose'
    ))
    parser.add_argument("--project", type=Path, default=Path.cwd())
    parser.add_argument("--repetitions", type=int, default=10)
    args = parser.parse_args()
    if not 1 <= args.repetitions <= 30:
        parser.error("--repetitions должно быть от 1 до 30")
    root = args.project.expanduser().resolve()
    if (
        not (root / "compose.yaml").is_file()
            or not (root / ".env").is_file()
    ):
        parser.error((
            'Запускай из папки vm_pattern_lab или передай её путь '
            'через --project'
        ))
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    folder = root / "results" / ("compose_" + stamp)
    report = {"started_at": datetime.now(timezone.utc).isoformat(),
        "runner_environment": "Docker Compose on user host",
              "host_platform": platform.platform(),
                  "host_python": sys.version,
              "scope": (
                  
                      'HTTP microservices + PostgreSQL + persistent '
                      'API model; '
                  
                  'no real VMs or Visual Studio measurements'
              ),
              "repetitions": args.repetitions, "checks": [],
                  "passed": False}
    lab = None
    preflight_ok = False
    try:
        lab = ComposeLab(root)
        report["runner_environment"] = lab.environment
        print("Проверка готовности сервисов...", flush=True)
        report["health"] = lab.health()
        report["postgres_version"] = lab.snapshot()["postgres_version"]
        preflight_ok = True
        print((
            'Сервисы готовы. Между сценариями очищаются заявки и '
            'объекты МОДЕЛИ.'
        ), flush=True)
        jobs = []
        for repeat in range(1, args.repetitions + 1):
            jobs += [(disk_case, ("count_only", repeat)), (disk_case,
                ("protected",
                repeat)),
                     (concurrent_case, ("racy_count", repeat)),
                         (concurrent_case,
                         ("protected", repeat))]
        jobs += [(equal_rules_case, ()), (replay_case, ())]
        for index, (test, parameters) in enumerate(jobs, 1):
            report["active_check"] = {"function": test.__name__,
                "parameters": parameters}
            result = test(lab, *parameters)
            result["passed"] = True
            report["checks"].append(result)
            print((
                '[{:02d}/{:02d}] PASS {:12s} {:12s} принято={:2d} '
                'отказ={:2d}'
            ).format(
                index, len(jobs), result["case"], result["mode"],
                    result["accepted"],
                    result["refused"]), flush=True)
            write_report(folder, report)
        report["passed"] = True
    except (AssertionError, RuntimeError, OSError, ValueError, KeyError,
        subprocess.TimeoutExpired,
            threading.BrokenBarrierError) as error:
        # Error messages include no Authorization headers or
        # connection passwords.
        report["error"] = "{}: {}".format(type(error).__name__,
            str(error))
        print("FAIL:", report["error"], file=sys.stderr, flush=True)
        if preflight_ok:
            try:
                report["failure_snapshot"] = lab.snapshot()
                report["failure_api"] = lab.api()
            except Exception:
                pass
    finally:
        if preflight_ok:
            try:
                # Do not leave the intentionally vulnerable baseline
                # enabled after a failure.
                if lab.snapshot()["config"]["mode"] != "protected":
                    lab.reset({"vm_count": 3, "disk_bytes": 40 * GIB,
                        "ram_mib": 1536,
                        "cpu_mcpu": 3000})
                lab.call("sr", "POST", "/lab/worker/resume")
                report["final_health"] = lab.health()
                check(lab.snapshot()["config"]["mode"] == "protected",
                    "Final mode is not protected")
            except Exception:
                report["cleanup_error"] = (
                    
                        'Could not restore/verify protected mode and '
                        'service '
                    
                    'readiness'
                )
                report["passed"] = False
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        write_report(folder, report)
    print("\nИтог: {}. Успешных проверок: {}.\nРезультаты: {}".format(
        "PASS" if report["passed"] else "FAIL", len(report["checks"]),
            folder),
            flush=True)
    print((
        'Модель API не создаёт реальные ВМ; нагрузка CPU/RAM и '
        'Visual Studio этим прогоном не измеряются.'
    ))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
