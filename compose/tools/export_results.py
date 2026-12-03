import csv
import hashlib
import json
import xml.etree.ElementTree as ET
from pathlib import Path

root=Path(__file__).resolve().parents[1]
out=root/"results"
data=json.loads((out/"logic_results.json").read_text())
suite=ET.parse(out/"junit.xml").getroot().find("testsuite")
assert suite is not None
assert int(suite.attrib["failures"])==int(suite.attrib["errors"])==0
cases=[]
requests=[]
for rec in data["records"]:
    if rec["case"].startswith("scenario_"):
        b=next(x for x in rec["after_execution"]["budgets"] if x["scope"]=="server")
        cases.append({"scenario":rec["case"],"mode":rec["mode"],"repetition":rec["repetition"],
                      "accepted":rec["accepted"],"refused":rec["refused"],
                      "allocated_vm_count":b["allocated"]["vm_count"],
                      "allocated_disk_gib":b["allocated"]["disk_bytes"]/(1024**3),
                      "allocated_ram_mib":b["allocated"]["ram_mib"],
                      "allocated_cpu_mcpu":b["allocated"]["cpu_mcpu"],
                      "model_create_calls":sum(a["calls"] for a in rec["api"]["attempts"])})
        for response in rec["responses"]:
            requests.append({"scenario":rec["case"],"mode":rec["mode"],"repetition":rec["repetition"],
                             "actor":response["actor"],"request_id":response["request_id"],
                             "http_status":response["http_status"],"client_ms":response["client_ms"],
                             "operation_id":response["response"].get("operation_id")})
for filename,rows in [("scenario_runs.csv",cases),("http_requests.csv",requests)]:
    with (out/filename).open("w",encoding="utf-8-sig",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
summary={"tests":int(suite.attrib["tests"]),"failures":int(suite.attrib["failures"]),
         "errors":int(suite.attrib["errors"]),"skipped":int(suite.attrib["skipped"]),
         "duration_s":float(suite.attrib["time"]),"scenario_runs":len(cases),
         "http_scenario_requests":len(requests),"real_vms":False,"visual_studio_measured":False,
         "postgres_version":data["postgres_version"],"compose_config_validated":True,
         "compose_containers_started":False}
(out/"summary.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2))
manifest={}
for directory in ["pattern","tests","tools","deploy"]:
    for p in sorted((root/directory).rglob("*")):
        if p.is_file() and '__pycache__' not in p.parts:
            manifest[str(p.relative_to(root))]=hashlib.sha256(p.read_bytes()).hexdigest()
for name in ["requirements.txt","Dockerfile","compose.yaml","README.md","REAL_VM_PLAN.md",
             "results/logic_results.json","results/junit.xml","results/scenario_runs.csv","results/http_requests.csv","results/summary.json"]:
    p=root/name
    if p.exists():
        manifest[name]=hashlib.sha256(p.read_bytes()).hexdigest()
(out/"sha256_manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2))
print(json.dumps(summary,ensure_ascii=False))
