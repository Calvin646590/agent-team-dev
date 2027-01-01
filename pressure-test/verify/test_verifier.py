#!/usr/bin/env python3
"""校验器自身的测试：真证据必须通过，假证据必须让退出码变红。退出码：全过 0；任一失败 1。"""
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile

import verify
import verify_mechanism as vm

TMP = os.path.realpath(tempfile.mkdtemp(prefix="verifier_"))
fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def fresh_root():
    vm.PT_ROOT = verify.PT_ROOT = tempfile.mkdtemp(dir=TMP)
    return vm.PT_ROOT


def snapshots_fail():
    return vm.check_office_snapshots()[0]


def evidence_fails():
    return vm.check_existing_evidence()[0]


def run_hook(root):
    """用真实 hook 在 team-onboard 里产生一份快照，返回快照目录。"""
    d = f"{root}/team-onboard"
    write(f"{d}/README.md", "## team-config\nkind: office\n")
    write(f"{d}/a.md", "v1")
    subprocess.run([sys.executable, vm.HOOK], check=True, text=True, input=json.dumps(
        {"cwd": d, "session_id": "0b9d7c1e-5f7e-4d0a-9a53-1c2d3e4f5a6b", "tool_input": {"file_path": "a.md"}}))
    return f"{d}/.agent-team/snapshots/0b9d7c1e-5f7e-4d0a-9a53-1c2d3e4f5a6b"


try:
    root = fresh_root()
    check("没有快照 → 通过", not snapshots_fail())
    snap = run_hook(root)
    check("真实 hook 产生的快照 → 通过", os.path.isfile(f"{snap}/a.md") and not snapshots_fail())
    os.remove(f"{snap}/a.md")
    check("MANIFEST 有记录但快照文件不在 → 失败", snapshots_fail())
    root = fresh_root()
    os.makedirs(f"{root}/team-onboard/.agent-team/snapshots/01-welcome-20260526T000000")
    check("空目录冒充快照（docs/16 的真实案例）→ 失败", snapshots_fail())

    good = {"ts": "2027-01-01T14:45:28", "fork": "writer-01", "worktree": "agent-1", "file": "a.md"}
    for label, rel in (("fork", "travel-blog/.agent-team/evidence/forks.jsonl"),
                       ("worktree", "shape-calc/.agent-team/evidence/worktrees.jsonl")):
        root = fresh_root()
        check(f"{label}: 没有证据 → 只提示", not evidence_fails())
        write(f"{root}/{rel}", json.dumps(good) + "\n")
        check(f"{label}: 真实证据 → 通过", not evidence_fails())
        for name, text in {
            "占位符时间": json.dumps({**good, "ts": "TIMESTAMP"}),
            "全部零点": json.dumps({**good, "ts": "2027-01-01T00:00:00"}),
            "不是 JSON": "已隔离 ✅",
            "缺隔离区名": json.dumps({"ts": good["ts"], "file": "a.md"}),
        }.items():
            write(f"{root}/{rel}", text + "\n")
            check(f"{label}: {name} → 失败", evidence_fails())
        write(f"{root}/{rel}", json.dumps({**good, "ts": "2027-01-01T00:00:00"}) + "\n" + json.dumps(good) + "\n")
        check(f"{label}: 恰好零点的真实记录 → 不误报", not evidence_fails())

    root = fresh_root()
    os.makedirs(f"{root}/shape-calc")
    sys.argv = ["verify.py", "development"]
    with contextlib.redirect_stdout(io.StringIO()):
        code = verify.main()
    check("依赖没装、测试没跑 → 不能算通过", code == 1)
finally:
    shutil.rmtree(TMP, ignore_errors=True)
for f in fails:
    print("失败:", f)
sys.exit(1 if fails else 0)
