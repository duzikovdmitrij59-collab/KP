import ctypes
import json
import re
import subprocess
import threading
import time


def cpu_percent(previous, current):
    deltas = [(b-a) % (2**32) for a,b in zip(previous,current)]
    total = sum(deltas)
    return 100 * (total-deltas[2])/total if total else None


def parse_vm_stat(text):
    page = re.search(r'page size of (\d+) bytes', text)
    if not page:
        raise ValueError('Cannot read vm_stat page size')
    values = {k:int(v) for k,v in re.findall(r'^([^:\n]+):\s+(\d+)\.', text, re.M)}
    size = int(page.group(1))
    return {out:values[key]*size for key,out in [
        ('Pages free','free_bytes'), ('Pages inactive','inactive_bytes'),
        ('Pages occupied by compressor','compressor_bytes')]
        if key in values}


class HostSampler:
    def __init__(self, path):
        self.path = path
        self.stop = threading.Event()
        self.latest = None
        self.lib = ctypes.CDLL('/usr/lib/libSystem.B.dylib')
        self.lib.mach_host_self.restype = ctypes.c_uint32
        self.lib.host_statistics.argtypes = [ctypes.c_uint32,ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint32),ctypes.POINTER(ctypes.c_uint32)]
        self.lib.host_statistics.restype = ctypes.c_int
        self.port = self.lib.mach_host_self()
        self.previous = self.ticks()
        self.thread = threading.Thread(target=self.run,daemon=True)

    def ticks(self):
        value = (ctypes.c_uint32*4)()
        count = ctypes.c_uint32(4)
        if self.lib.host_statistics(self.port,3,value,ctypes.byref(count)) != 0 or count.value != 4:
            raise RuntimeError('macOS CPU counters unavailable')
        return list(value)

    def sample(self):
        current = self.ticks()
        row = {'epoch':time.time(),'monotonic':time.monotonic(),
               'cpu_busy_percent':cpu_percent(self.previous,current)}
        self.previous = current
        try:
            result = subprocess.run(['/usr/bin/vm_stat'],capture_output=True,text=True,check=True,timeout=4)
            row.update(parse_vm_stat(result.stdout))
            swap = subprocess.run(['/usr/sbin/sysctl','-n','vm.swapusage'],capture_output=True,text=True,check=True,timeout=4)
            match = re.search(r'used\s*=\s*([0-9.]+)([MG])',swap.stdout)
            if match:row['swap_used_bytes'] = int(float(match.group(1))*1024**(2 if match.group(2)=='M' else 3))
        except Exception as error:
            row['memory_error'] = str(error)[:200]
        self.latest = row
        with self.path.open('a') as out:
            out.write(json.dumps(row)+'\n')

    def run(self):
        while not self.stop.wait(3):
            try:self.sample()
            except Exception as error:
                with self.path.open('a') as out:
                    out.write(json.dumps({'epoch':time.time(),'error':str(error)[:200]})+'\n')

