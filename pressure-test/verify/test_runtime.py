#!/usr/bin/env python3
"""第 3 层：在真实 Claude Code 运行时里跑插件（模型由本地假模型代替，见 runtime.py）。

单元测试喂给 hook 的 payload 是我们以为的样子；这里的 payload、时机和权限判断都来自运行时本身。
退出码：全过 0；任一失败 1；找不到 Claude Code 可执行文件 77（跳过，不算通过）。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

from runtime import PLUGIN, find_claude, run_session, tool

TMP = os.path.realpath(tempfile.mkdtemp(prefix="agentteam_rt_"))
fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or not detail else f"\n     {detail}"))
    if not cond:
        fails.append(name)


def write(path, text=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def jsonl(path):
    return [json.loads(line) for line in read(path).splitlines() if line.strip()]


def git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True).stdout.strip()


def project(kind, agents):
    """agents: {name: write glob}。返回已提交的 git 项目。"""
    d = tempfile.mkdtemp(dir=TMP)
    write(f"{d}/README.md", f"# demo\n\n## team-config\n```yaml\nkind: {kind}\n"
                            "files_scope_enforcement: strict\n```\n")
    write(f"{d}/.gitignore", ".agent-team/\n.claude/worktrees/\n")
    for name, scope in agents.items():
        write(f"{d}/.claude/agents/{name}.md",
              f"---\nname: {name}\ndescription: {name}\ntools: [Read, Write, Edit, Bash]\n"
              f"files_scope:\n  write: [\"{scope}\"]\n---\n你是 {name}。\n")
    git(d, "init", "-q", "-b", "main")
    git(d, "add", "-A")
    git(d, "commit", "-qm", "init")
    return d


def healthy(run):
    ok = run.code == 0 and not run.errors and run.events
    check("会话正常结束", ok, f"rc={run.code} {run.errors} {run.stderr[-400:]}")
    return ok


def test_plugin_loads():
    d = project("development", {"dev": "src/**"})
    run = run_session(d, {"main": [tool("Skill", skill="agent-team:scheduler")]})
    if not healthy(run):
        return
    info = run.init()
    check("插件被加载", any(p["name"] == "agent-team" for p in info["plugins"]))
    check("3 个 skill 可用", {f"agent-team:{s}" for s in ("coordinator", "scheduler", "mediator")} <= set(info["skills"]))
    check("2 个框架 agent 可用", {"agent-team:merger", "agent-team:requirement-gatherer"} <= set(info["agents"]))
    check("命令可用", "agent-team:agent-team" in info["slash_commands"])


def test_strict_scope():
    """主工作区与 worktree 里各写一个范围内、一个越界文件。"""
    d = project("development", {"dev": "src/**"})
    run = run_session(d, {
        "main": [[tool("Agent", description="a", subagent_type="dev", prompt="[[script:sub]]"),
                  tool("Agent", description="b", subagent_type="dev", prompt="[[script:sub]]",
                       isolation="worktree")]],
        "sub": [tool("Write", file_path="src/ok.ts", content="1"),
                tool("Write", file_path="evil.ts", content="1")]})
    if not healthy(run):
        return
    trees = [line.split()[0] for line in git(d, "worktree", "list").splitlines()]
    check("worktree 已创建", len(trees) == 2, str(trees))
    check("范围内写入成功", all(os.path.exists(f"{t}/src/ok.ts") for t in trees))
    check("越界写入被拦", not any(os.path.exists(f"{t}/evil.ts") for t in trees))
    check("拒绝原因反馈给 agent", run.failed("files_scope.write"))
    files = [r["file"] for r in jsonl(f"{d}/.agent-team/evidence/worktrees.jsonl")]
    check("留痕只含真正写成的文件", files == ["src/ok.ts"], str(files))


def test_fork_and_snapshot():
    d = project("content", {"writer": "content/**"})
    run = run_session(d, {
        "main": [tool("Agent", description="w", subagent_type="writer", prompt="[[script:sub]]")],
        "sub": [tool("Write", file_path=f"{d}/.agent-team/forks/writer-01/content/a.md", content="x"),
                tool("Write", file_path=f"{d}/.agent-team/forks/writer-01/other.md", content="x")]})
    if healthy(run):
        files = [r["file"] for r in jsonl(f"{d}/.agent-team/evidence/forks.jsonl")]
        check("fork 留痕只含真正写成的文件", files == ["content/a.md"], str(files))

    d = project("office", {"hr": "docs/**"})
    write(f"{d}/docs/a.md", "原文")
    run = run_session(d, {
        "main": [tool("Agent", description="h", subagent_type="hr", prompt="[[script:sub]]")],
        "sub": [tool("Read", file_path=f"{d}/docs/a.md"),
                tool("Edit", file_path=f"{d}/docs/a.md", old_string="原文", new_string="改后")]})
    if healthy(run):
        session = run.init()["session_id"]
        check("office 覆盖前自动快照", read(f"{d}/docs/a.md") == "改后"
              and read(f"{d}/.agent-team/snapshots/{session}/docs/a.md") == "原文")


def main():
    if not find_claude():
        print("SKIP 找不到 Claude Code 可执行文件（设置 CLAUDE_BIN 或安装 claude）")
        return 77
    try:
        names = sys.argv[1:] or [n for n in globals() if n.startswith("test_")]
        for name in names:
            print(f"■ {name}")
            globals()[name]()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print(f"\n{'失败: ' + '；'.join(fails) if fails else '真实运行时测试全过'}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
