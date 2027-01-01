#!/usr/bin/env python3
"""hook 安全回归：scope 绕过、借符号链接 / 伪造 .git 写到项目外、合法写入被误拦。
真实文件 + 真实子进程。退出码：全过 0；任一失败 1。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

PLUGIN = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "agent-team")
HOOKS = os.path.join(PLUGIN, "hooks")
TMP = os.path.realpath(tempfile.mkdtemp(prefix="hooksec_"))
fails = []


def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        fails.append(name)


def tmpdir():
    return tempfile.mkdtemp(dir=TMP)


def write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def run(hook, cwd, target, agent="dev", session="s1"):
    payload = {"cwd": cwd, "session_id": session, "agent_type": agent,
               "tool_input": {"file_path": target}}
    r = subprocess.run([sys.executable, os.path.join(HOOKS, hook)], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=30)
    if r.returncode or r.stderr:
        fails.append(f"{hook} 异常: {r.stderr}")
    return '"deny"' in r.stdout


def project(scope='  write: ["src/**"]', strict="strict", fname="dev.md", config="kind: development"):
    d = tmpdir()
    write(f"{d}/README.md", f"## team-config\n```yaml\n{config}\nfiles_scope_enforcement: {strict}\n```\n")
    write(f"{d}/.claude/agents/{fname}", f"---\nname: dev\nfiles_scope:\n{scope}\n---\nx\n")
    os.makedirs(f"{d}/src")
    return d


def git(d, *args):
    subprocess.run(["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True)


def scope_tests():
    def denied(d, target, cwd=None):
        return run("files-scope-guard.py", cwd or d, target)

    d = project()
    outside = tmpdir()
    os.symlink(outside, f"{d}/src/link")
    check("符号链接逃逸 → deny", denied(d, "src/link/x"))
    check("../ 逃逸 → deny", denied(d, "src/../package.json"))
    check("task 文件写回 → allow", not denied(d, ".agent-team/tasks/01-a.md"))
    check("index.md → deny", denied(d, ".agent-team/tasks/index.md"))
    check("fork 内范围内 → allow", not denied(d, ".agent-team/forks/dev-01/src/a.ts"))
    check("fork 内越界 → deny", denied(d, ".agent-team/forks/dev-01/package.json"))
    write(f"{d}/.agent-team/forks/dev-01/README.md", "team-config\nfiles_scope_enforcement: advisory\n")
    check("fork 副本关 strict 无效 → deny", denied(d, "package.json", f"{d}/.agent-team/forks/dev-01"))

    for label, scope in {
        "write: [] 只读": "  write: []",
        "标量 write": '  write: "src/**"',
        "块列表 + 注释": '  write:\n    # 说明\n    - "src/**"  # 源码\n  read: ["**"]',
        "多行行内列表": '  write: [\n    "src/**",\n    "lib/**"\n  ]',
        "无引号行内": "  write: [src/**, lib/**]",
        "read 在前": '  read: ["**"]\n  write: ["src/**"]',
    }.items():
        d = project(scope)
        check(f"{label}: 越界 → deny", denied(d, "package.json") and denied(d, "x"))
        if "[]" not in scope:
            check(f"{label}: 范围内 → allow", not denied(d, "src/a.ts"))
    check("未声明 write → 不限制", not denied(project('  read: ["**"]'), "package.json"))
    check('strict 带引号与注释仍生效', denied(project(strict='"strict"  # 开'), "package.json"))
    check("advisory → allow", not denied(project(strict="advisory  # strict"), "package.json"))
    check("文件名 ≠ name 仍生效", denied(project(fname="other.md"), "package.json"))
    d = project('  write: ["src/**/t.ts"]')
    check("**/ 不匹配半截文件名", denied(d, "src/evilt.ts"))
    check("**/ 匹配零层与多层", not denied(d, "src/t.ts") and not denied(d, "src/a/b/t.ts"))

    d = project('  write: ["src/**", "README.md"]')
    write(f"{d}/.gitignore", ".claude/\n")
    git(d, "init", "-q"); git(d, "add", "-A"); git(d, "commit", "-qm", "x")
    wt = os.path.join(tmpdir(), "wt")
    git(d, "worktree", "add", "-q", wt, "-b", "b1")
    for label, cwd in (("主仓库", d), ("worktree", wt)):
        check(f"worktree 范围内（cwd={label}）→ allow", not denied(d, f"{wt}/src/a.ts", cwd))
        check(f"worktree 越界（cwd={label}）→ deny", denied(d, f"{wt}/package.json", cwd))
    check("worktree 内写回主仓库 task → allow", not denied(d, f"{d}/.agent-team/tasks/01.md", wt))
    write(f"{wt}/README.md", "team-config\nfiles_scope_enforcement: advisory\n")
    check("worktree 副本关 strict 无效 → deny", denied(d, f"{wt}/package.json", wt))


def write_tests():
    victim = os.path.join(tmpdir(), "rc")
    write(victim, "orig")
    d = project()
    os.makedirs(f"{d}/.agent-team/evidence")
    os.symlink(victim, f"{d}/.agent-team/evidence/forks.jsonl")
    run("fork-evidence-guard.py", d, ".agent-team/forks/f/a.md")
    check("证据文件是符号链接 → 不写", read(victim) == "orig")

    d, outside = project(), tmpdir()
    os.symlink(outside, f"{d}/.agent-team")
    run("fork-evidence-guard.py", d, ".agent-team/forks/f/a.md")
    check(".agent-team 是符号链接 → 不写", not os.listdir(outside))

    d, outside = project(), tmpdir()
    write(f"{d}/.git", f"gitdir: {outside}/.git/worktrees/x\n")
    run("worktree-evidence-guard.py", d, "src/a")
    check("伪造 .git 指针 → 不写", not os.listdir(outside))

    d, outside = project(config="kind: office"), tmpdir()
    write(f"{d}/sub/a.md", "v1")
    os.makedirs(f"{d}/.agent-team")
    os.symlink(outside, f"{d}/.agent-team/snapshots")
    run("office-snapshot-guard.py", d, "sub/a.md")
    check("snapshots 是符号链接 → 不写", not os.listdir(outside))
    os.remove(f"{d}/.agent-team/snapshots")
    run("office-snapshot-guard.py", f"{d}/sub", "a.md", session="..")
    check("子目录 cwd + 异常 session → 正常快照",
          os.path.isfile(f"{d}/.agent-team/snapshots/nosession/sub/a.md"))


def launch_test():
    root = os.path.join(tmpdir(), "has space")
    shutil.copytree(HOOKS, f"{root}/hooks")
    with open(f"{root}/hooks/hooks.json", encoding="utf-8") as f:
        commands = [h["command"] for event in json.load(f)["hooks"].values()
                    for g in event for h in g["hooks"]]
    codes = [subprocess.run(c, shell=True, input="{}", text=True, capture_output=True,
                            env={**os.environ, "CLAUDE_PLUGIN_ROOT": root}).returncode
             for c in commands]
    check("插件路径含空格仍能启动全部 hook", codes and not any(codes))


try:
    scope_tests()
    write_tests()
    launch_test()
finally:
    shutil.rmtree(TMP, ignore_errors=True)
for f in fails:
    print("失败:", f)
sys.exit(1 if fails else 0)
