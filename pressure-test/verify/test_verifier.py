#!/usr/bin/env python3
"""校验器自身的测试：真证据必须通过，假证据必须让退出码变红。退出码：全过 0；任一失败 1。"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile

import harness
import verify
import verify_mechanism as vm
from harness import TMP, check, write
from test_dag import Lab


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


def test_snapshots():
    root = fresh_root()
    check("没有快照 → 通过", not snapshots_fail())
    snap = run_hook(root)
    check("真实 hook 产生的快照 → 通过", os.path.isfile(f"{snap}/a.md") and not snapshots_fail())
    os.remove(f"{snap}/a.md")
    check("MANIFEST 有记录但快照文件不在 → 失败", snapshots_fail())
    root = fresh_root()
    os.makedirs(f"{root}/team-onboard/.agent-team/snapshots/01-welcome-20260526T000000")
    check("空目录冒充快照（docs/16 的真实案例）→ 失败", snapshots_fail())


def test_isolation_evidence():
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


def test_archived_round():
    """accept 把任务记录归档到 history/；用真实内核产生归档，核对仍然有效。"""
    lab = Lab("content", repo=f"{fresh_root()}/travel-blog")

    def delivered():
        return verify.verify_artifacts("content", verify.SCENARIOS["content"])
    check("没有任务记录 → 失败", delivered()[1] != [])
    lab.task("01-a", "writer")
    lab.finish_all()
    check("还没 accept，主工作区没有交付物 → 失败", delivered() == (0, ["[01-a] 缺文件: content/01-a.txt"]), delivered())
    lab.dag("accept")
    check("accept 后按归档核对 → 通过", delivered() == (1, []), delivered())
    lab.task("02-b", "writer")
    lab.finish_all()
    lab.dag("reject")
    check("被 reject 的轮次不算交付", delivered() == (1, []), delivered())
    os.remove(f"{lab.root}/content/01-a.txt")
    check("交付物后来没了 → 失败", delivered() == (0, ["[01-a] 缺文件: content/01-a.txt"]), delivered())


def test_tests_not_run():
    root = fresh_root()
    os.makedirs(f"{root}/shape-calc")
    sys.argv[1:] = ["development"]
    with contextlib.redirect_stdout(io.StringIO()):
        code = verify.main()
    check("依赖没装、测试没跑 → 不能算通过", code == 1)


def test_docs_index():
    root = os.path.join(tempfile.mkdtemp(dir=TMP), "repo")
    write(f"{root}/README.md", "[甲](docs/01-甲.md)\n")
    write(f"{root}/docs/01-甲.md", "[首页](../README.md#目录) [外部](https://example.com/x.md)\n```\n[示例](没有.md)\n```\n")
    check("文档都列进 README、链接有效 → 通过", not vm.check_docs(root)[0], vm.check_docs(root))
    write(f"{root}/docs/02-乙.md", "[甲](01-%E7%94%B2.md)\n")
    check("新文档没列进 README → 失败", vm.check_docs(root)[0])
    write(f"{root}/README.md", "[甲](docs/01-甲.md) [乙](docs/02-乙.md)\n")
    check("补上 → 通过", not vm.check_docs(root)[0], vm.check_docs(root))
    write(f"{root}/docs/02-乙.md", "[旧名](01-旧名.md)\n")
    check("链接指向不存在的文件 → 失败", vm.check_docs(root)[0])
    write(f"{root}/../旁边的文件.md", "x")
    write(f"{root}/docs/02-乙.md", "[x](../../旁边的文件.md)\n")
    check("链接指到仓库外面 → 失败", vm.check_docs(root)[0])
    write(f"{root}/agent-team/README.md", "[自己](README.md)\n")
    for link, fails in (("../agent-team/README.md", True), ("https://github.com/Calvin646590/agent-team/blob/main/README.md", False),
                        ("https://github.com/Calvin646590/agent-team/blob/main/旧名.md", True),
                        ("https://github.com/Calvin646590/agent-team-dev/blob/main/docs/01-甲.md", False)):
        write(f"{root}/docs/02-乙.md", f"[x]({link})\n")
        check(f"{link} → {'失败' if fails else '通过'}", vm.check_docs(root)[0] == fails, vm.check_docs(root))


if __name__ == "__main__":
    sys.exit(harness.main())
