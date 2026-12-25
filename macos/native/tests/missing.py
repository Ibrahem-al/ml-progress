"""List the functions of core.h that only exist as weak stubs. Usage: missing.py <object dir>"""
import glob
import os
import subprocess
import sys

B = sys.argv[1]


def symbols(path):
    out = subprocess.run(["nm", "-U", path], capture_output=True, text=True).stdout
    return {line.split()[-1] for line in out.splitlines() if len(line.split()) == 3}


stubs = symbols(os.path.join(B, "stubs.o"))
real = set()
for p in glob.glob(os.path.join(B, "*.o")):
    if os.path.basename(p) != "stubs.o":
        real |= symbols(p)
names = subprocess.run(["c++filt"], input="\n".join(sorted(stubs - real)), capture_output=True, text=True).stdout.splitlines()
names = [n for n in names if n.startswith(("Core::", "u::", "lifecycle::"))]
print("\n".join(names))
print("%d still missing" % len(names))
