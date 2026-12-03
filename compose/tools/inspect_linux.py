"""Read-only host information. No VM changes, no secrets, no network calls."""
import json
import os
import platform
import shutil
from pathlib import Path

cpu=Path('/proc/cpuinfo').read_text() if Path('/proc/cpuinfo').exists() else ''
memory=Path('/proc/meminfo').read_text().splitlines() if Path('/proc/meminfo').exists() else []
print(json.dumps({
    'os':platform.platform(),'cpu_count':os.cpu_count(),'kvm_device':Path('/dev/kvm').exists(),
    'cpu_virtualization_flag':any(x in cpu.split() for x in ['vmx','svm']),
    'memory':[x for x in memory if x.startswith(('MemTotal:','MemAvailable:'))],
    'disk_free_gib':round(shutil.disk_usage('.').free/1024**3,2),
    'tools':{x:bool(shutil.which(x)) for x in ['docker','virsh','qm','VBoxManage','qemu-system-x86_64']}
},ensure_ascii=False,indent=2))
