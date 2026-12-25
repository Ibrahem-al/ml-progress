#!/usr/bin/env python3
"""Rare faults that must not pass in silence (port 7854):
- SQLite has no memory for one value of a new job: the answer is an error and nothing is stored, instead of a job without that value.
- commands with very many arguments run through `mlp run`: more than mlp-run has room for, and just below.
usage: edge_check.py <mlpd> <mlp-run>"""
import os, sqlite3, subprocess, sys, tempfile
N = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLI = os.path.join(N, "..", "..", "bin", "mlp")
sys.path.insert(0, N + "/tests")
from mlpd_instance import Mlpd
MLPD, RUN, PORT, bad = os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2]), 7854, []
FAULT = r"""
#include <sqlite3.h>
#include <stdio.h>
#include <unistd.h>
static sqlite3_mem_methods mem;
static int fail;
static void *alloc(int n){
 if(fail && n>=40005){fail=0;return NULL;}
 return mem.xMalloc(n);
}
static int opened(const char*path,sqlite3**db,int flags,const char*v){
 static int once;
 if(!once++){
 sqlite3_mem_methods rep;
 if(sqlite3_config(SQLITE_CONFIG_GETMALLOC,&mem))_exit(80);
 rep=mem;rep.xMalloc=alloc;
 if(sqlite3_config(SQLITE_CONFIG_MALLOC,&rep))_exit(81);
 }
 return sqlite3_open_v2(path,db,flags,v);
}
static int limited(sqlite3_stmt*s,int n,const char*t,int len,void(*d)(void*)){
 fail=len==40005;
 int rc=sqlite3_bind_text(s,n,t,len,d);
 fail=0;
 if(len==40005){fprintf(stderr,"bind rc=%d\n",rc);if(rc!=SQLITE_NOMEM)_exit(82);}
 return rc;
}
__attribute__((used,section("__DATA,__interpose"))) static const void *hooks[]={opened,sqlite3_open_v2,limited,sqlite3_bind_text};
"""
with tempfile.TemporaryDirectory() as h:
    open(h + "/fault.c", "w").write(FAULT)
    subprocess.run(["clang", "-dynamiclib", h + "/fault.c", "-lsqlite3", "-o", h + "/fault.dylib"], check=True)
    with Mlpd(MLPD, PORT, home=h, keep=True, DYLD_INSERT_LIBRARIES=h + "/fault.dylib") as m:
        code, d = m.req("POST", "/jobs", {"label": "test", "resume_cmd": "echo " + "a" * 40000})
        rows = sqlite3.connect(m.db).execute("select length(resume_cmd) from jobs").fetchall()
        print("no memory for a value:", code, rows, "" if "bind rc=7" in m.tail() else "(the fault did not happen)")
        if code != 500 or rows or "bind rc=7" not in m.tail(): bad.append("no memory for a value")
with tempfile.TemporaryDirectory() as h, Mlpd(MLPD, PORT, home=h, keep=True) as m:
    env = dict(m.env, MLP_URL="http://127.0.0.1:%d" % PORT, HOME=h, MLP_RUN_HELPER=RUN)
    for k, a in ((31990, ""), (32005, ""), (60000, ""), (300, "x" * 300)):
        p = subprocess.run([sys.executable, "-B", CLI, "run", "--cpu", "1", "--ram", "1", "--label", "Argument counts", "--why", "Checks argument counts near the limit.",
                            "--", "/bin/sh", "-c", 'echo "$#"', "w"] + [a] * k, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, timeout=60)
        left = sqlite3.connect(m.db).execute("select (select count(*) from sessions where status='active') + (select count(*) from jobs where state!='finished')").fetchone()[0]
        print(k, "arguments:", p.returncode, p.stdout.strip(), p.stderr.strip()[:200], "left open: %d" % left)
        if p.returncode or p.stdout.strip() != str(k) or left: bad.append("%d arguments" % k)
print("ok" if not bad else "FAILED: " + ", ".join(bad))
sys.exit(bool(bad))
