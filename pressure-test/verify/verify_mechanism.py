#!/usr/bin/env python3
"""
agent-team 编排机制完整性校验器（诚实复审 item 1 · 防欺骗层）。

verify.py 只证明「交付物存在」——但一个 LLM 完全可以一次性把所有文件写出来、
再编一段 log 谎称"DAG 调度 + fork 隔离 + 快照"都跑过。本脚本专门抓这种叙述造假：
检查编排机制是否在磁盘上留下了**真实、不可伪造**的痕迹。

检查的痕迹：
  - office 写前快照：每个快照目录须有 hook 写的 MANIFEST.jsonl，且记录与磁盘上的快照文件对得上
  - directory-fork / git-worktree：.agent-team/evidence/*.jsonl 的记录须可解析、时间真实、字段完整
  - log.md 时间戳真实性：启发式，仅 WARN
没有证据（旧实测早于 evidence hook）只提示；有证据但对不上就判失败。

退出码：通过或仅有提示 0；发现造假或机制缺失 1。
"""
import glob
import sys
import os
import re
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import unquote

PT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_ROOT = os.path.dirname(PT_ROOT)
HOOK = os.path.join(REPO_ROOT, "agent-team", "hooks", "office-snapshot-guard.py")
HOOKS_JSON = os.path.join(REPO_ROOT, "agent-team", "hooks", "hooks.json")
HOOK_SELFTEST = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "test_office_snapshot_hook.py")
G, R, Y, B, X = "\033[32m", "\033[31m", "\033[33m", "\033[1m", "\033[0m"


def ok(s):     return f"{G}PASS{X} {s}"
def bad(s):    return f"{R}FAIL{X} {s}"
def warn(s):   return f"{Y}WARN{X} {s}"


def read_records(path):
    """读 hook 写的 .jsonl。返回 (记录, 问题)；有任何一行不可信就给出问题。"""
    try:
        with open(path, encoding="utf-8") as f:
            recs = [json.loads(line) for line in f if line.strip()]
        times = [datetime.fromisoformat(r["ts"]) for r in recs]
    except (OSError, ValueError, KeyError, TypeError) as e:
        return [], f"无法解析或时间戳非法: {e!r}"
    if not recs:
        return [], "没有任何记录"
    # 手打占位符的特征是每条都恰好零点；单条恰好零点可以是真的
    if all((t.hour, t.minute, t.second) == (0, 0, 0) for t in times):
        return [], "全部时间戳都恰好零点，疑似占位符"
    return recs, None


def snapshot_problem(project, snap_dir):
    """真实快照必有 hook 写的 MANIFEST，且每条记录都能在磁盘上找到对应文件。"""
    recs, problem = read_records(os.path.join(snap_dir, "MANIFEST.jsonl"))
    if problem:
        return f"MANIFEST.jsonl {problem}"
    missing = [str(r.get("snapshot")) for r in recs
               if not os.path.isfile(os.path.join(project, str(r.get("snapshot"))))]
    return f"记录了快照但文件不存在: {', '.join(missing)}" if missing else None


def check_office_snapshots():
    """office 写前快照机制取证（item 6 后：机制已从 prompt 剧场改为真实 hook 代码）。

    正确语义：快照只针对「覆盖已存在文件」。office 测试若全是新建文件，
    零快照是**正确**结果，不应判负。因此本检查不再数"应有几个快照"，而是验证：
      1. 真实 hook 代码存在且已在 hooks.json 注册
      2. hook 自测通过（真覆盖→真快照→真时间戳），以退出码为准
      3. 任何已有快照目录都要与它的 MANIFEST 对得上
    返回 (fail_bool, lines)。
    """
    lines, fail = [], False

    # 1. hook 存在 + 注册
    if not os.path.isfile(HOOK):
        return True, [bad(f"office 快照 hook 不存在: {os.path.relpath(HOOK, REPO_ROOT)}")]
    lines.append("  " + ok(f"真实 hook 存在: agent-team/hooks/office-snapshot-guard.py"))
    try:
        registered = "office-snapshot-guard.py" in open(HOOKS_JSON, encoding="utf-8").read()
    except Exception:
        registered = False
    if registered:
        lines.append("  " + ok("已在 hooks.json 的 PreToolUse 注册（写操作自动触发，不靠 LLM 自觉）"))
    else:
        fail = True
        lines.append("  " + bad("hook 未在 hooks.json 注册 —— 不会被运行时触发"))

    # 2. hook 自测（真实文件 + 真实子进程 + 真实时间戳）
    if os.path.isfile(HOOK_SELFTEST):
        try:
            r = subprocess.run([sys.executable, HOOK_SELFTEST],
                               capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                lines.append("  " + ok("hook 自测通过：真覆盖→真快照→真 ISO 时间戳（test_office_snapshot_hook.py exit 0）"))
            else:
                fail = True
                lines.append("  " + bad(f"hook 自测失败 exit={r.returncode}：\n{r.stdout.strip()}"))
        except Exception as e:
            fail = True
            lines.append("  " + bad(f"hook 自测无法运行: {e}"))
    else:
        fail = True
        lines.append("  " + bad("缺 test_office_snapshot_hook.py 自测"))

    # 3. 已有快照与 MANIFEST 对账
    for proj in ("team-onboard", "travel-blog", "market-report"):
        project = os.path.join(PT_ROOT, proj)
        snap_root = os.path.join(project, ".agent-team", "snapshots")
        for d in sorted(os.listdir(snap_root)) if os.path.isdir(snap_root) else []:
            problem = os.path.isdir(os.path.join(snap_root, d)) and snapshot_problem(
                project, os.path.join(snap_root, d))
            if problem:
                fail = True
                lines.append("  " + bad(f"快照不可信: {proj}/.agent-team/snapshots/{d} —— {problem}"))
    return fail, lines


def check_log_authenticity(scenario, project_dir):
    """log.md 时间戳真实性启发式：真跑会调 date 留下 HH:MM:SS；造假常留裸日期。
    仅作 WARN（启发式，不作判负的硬依据）。"""
    log = os.path.join(project_dir, ".agent-team", "log.md")
    if not os.path.exists(log):
        return [warn(f"{scenario}: 无 log.md")]
    with open(log, encoding="utf-8") as f:
        text = f.read()
    content_lines = [l for l in text.splitlines()
                     if l.strip() and not l.lstrip().startswith("#")
                     and re.search(r"\d", l)]
    real_ts = sum(1 for l in content_lines if re.search(r"\d{2}:\d{2}:\d{2}", l))
    if content_lines and real_ts == 0:
        return [warn(f"{scenario}: log.md 全部 {len(content_lines)} 条记录都无秒级时间戳 —— "
                     f"疑似未真实调用 date，编排过程可能是事后叙述")]
    return [ok(f"{scenario}: log.md 含 {real_ts} 条真实秒级时间戳")]


# 脚本名 → 它证明了什么
SELFTESTS = {
    "test_dag.py": "调度内核：依赖、并发、重试、核验、合并、accept / reject",
    "test_files_scope_hook.py": "strict 写入范围守卫",
    "test_hook_security.py": "hook 安全回归：绕过、越权写入、误拦",
    "test_fork_evidence_hook.py": "directory-fork 隔离留痕",
    "test_worktree_evidence_hook.py": "git-worktree 隔离留痕",
    "test_verifier.py": "校验器自身：真证据须通过，假证据须变红",
}


def run_selftest(script):
    """返回 (fail_bool, line)。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), script)
    try:
        r = subprocess.run([sys.executable, path], capture_output=True, text=True, timeout=600)
    except Exception as e:
        return True, bad(f"{SELFTESTS[script]}（{script} 无法运行: {e}）")
    if r.returncode == 0:
        return False, ok(f"{SELFTESTS[script]}（{script}）")
    return True, bad(f"{SELFTESTS[script]}（{script} exit={r.returncode}）\n{r.stdout.strip()}\n{r.stderr.strip()}")


def check_existing_evidence():
    """核对各项目里已有的隔离证据。返回 (fail_bool, lines)。"""
    fail, lines = False, []
    for name, proj, filename, key in [
            ("content", "travel-blog", "forks.jsonl", "fork"),
            ("research", "market-report", "forks.jsonl", "fork"),
            ("development", "shape-calc", "worktrees.jsonl", "worktree")]:
        path = os.path.join(PT_ROOT, proj, ".agent-team", "evidence", filename)
        if not os.path.exists(path):
            lines.append(warn(f"{name}({proj}): 无 {key} 证据 —— 实测早于 evidence hook，重跑后自动留痕"))
            continue
        recs, problem = read_records(path)
        if not problem and not all(r.get(key) and r.get("file") for r in recs):
            problem = f"有记录缺少 {key} / file 字段"
        if problem:
            fail = True
            lines.append(bad(f"{name}({proj}): 证据不可信 —— {problem}"))
        else:
            lines.append(ok(f"{name}({proj}): {len(recs)} 条证据，涉及 {len({r[key] for r in recs})} 个 {key}"))
    return fail, lines


def check_release():
    """已安装的用户只在版本号变化时才收到更新，所以版本号、CHANGELOG 和安装清单要一致。返回 (fail_bool, line)。"""
    manifest = {}
    for name in ("plugin", "marketplace"):
        with open(os.path.join(REPO_ROOT, "agent-team", ".claude-plugin", f"{name}.json"), encoding="utf-8") as f:
            manifest[name] = json.load(f)
    with open(os.path.join(REPO_ROOT, "docs", "13-CHANGELOG.md"), encoding="utf-8") as f:
        latest = re.search(r"(?m)^## \[([\d.]+)\]", f.read()).group(1)
    name, version = manifest["plugin"]["name"], manifest["plugin"]["version"]
    if version != latest:
        return True, bad(f"plugin.json 是 {version}，CHANGELOG 最新是 {latest}")
    if [p["name"] for p in manifest["marketplace"]["plugins"]] != [name]:
        return True, bad(f"marketplace.json 没有列出 {name}")
    return False, ok(f"{name} {version}：plugin.json、marketplace.json、CHANGELOG 一致")


def check_docs(root):
    """目录要跟得上文件：docs/ 的每一项都列进 README，指向两个仓库的链接都指到存在的文件。返回 (fail_bool, line)。

    子模块里的内容要写完整网址：相对链接在本地打得开，在 GitHub 网页上是 404。
    """
    plugin = os.path.join(root, "agent-team")

    def read(path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def inside(path, folder):
        return os.path.relpath(path, folder).split(os.sep)[0] != ".."
    index = read(os.path.join(root, "README.md"))
    problems = [f"README 没有列出 docs/{name}" for name in sorted(os.listdir(os.path.join(root, "docs")))
                if name[0] != "." and f"](docs/{name}" not in index]
    pages = [os.path.join(plugin, "README.md"), os.path.join(root, "README.md"), os.path.join(root, "pressure-test", "verify", "README.md")]
    pages += sorted(glob.glob(os.path.join(glob.escape(root), "docs", "**", "*.md"), recursive=True))
    for page in filter(os.path.isfile, pages):
        for link in re.findall(r"\]\(([^)\s#]+)", re.sub(r"(?s)```.*?```", "", read(page))):
            own = re.match(r"https://github\.com/Calvin646590/agent-team(-dev)?/(?:blob|tree)/main/(.+)", link)
            if own:
                target = os.path.join(root if own.group(1) else plugin, unquote(own.group(2)))
                reachable = True
            elif ":" in link:
                continue
            else:
                target = os.path.normpath(os.path.join(os.path.dirname(page), unquote(link)))
                reachable = inside(target, plugin) if inside(page, plugin) else inside(target, root) and not inside(target, plugin)
            if not reachable or not os.path.exists(target):
                problems.append(f"{os.path.relpath(page, root)} 的链接在 GitHub 上打不开：{link}")
    return (True, bad("；".join(problems))) if problems else (False, ok("docs/ 全部列进 README，文档里的链接都有效"))


def main():
    print(f"{B}agent-team 编排机制完整性校验（防叙述造假）{X}\n")
    any_fail = False

    print(f"{B}■ office 写前快照机制{X}")
    fail, lines = check_office_snapshots()
    for l in lines:
        print(l)
    any_fail = any_fail or fail
    print()

    print(f"{B}■ 代码强制层自测（退出码裁决）{X}")
    with ThreadPoolExecutor() as pool:
        for fail, line in pool.map(run_selftest, SELFTESTS):
            print("  " + line)
            any_fail = any_fail or fail
    print()

    print(f"{B}■ 已有隔离证据对账{X}")
    fail, lines = check_existing_evidence()
    for l in lines:
        print("  " + l)
    any_fail = any_fail or fail
    print()

    print(f"{B}■ 发布信息与文档目录{X}")
    for fail, line in (check_release(), check_docs(REPO_ROOT)):
        print("  " + line)
        any_fail = any_fail or fail
    print()

    print(f"{B}■ log.md 时间戳真实性（启发式 WARN）{X}")
    for name, d in [("content", "travel-blog"), ("research", "market-report"),
                    ("office", "team-onboard")]:
        for l in check_log_authenticity(name, os.path.join(PT_ROOT, d)):
            print("  " + l)
    print()

    print(f"{B}■ 边界{X}")
    print("  " + warn("任务怎么拆、派谁、产物内容好不好，仍取决于模型；本套件只证明流程和隔离由代码保证"))
    print()

    if any_fail:
        print(f"{R}{B}结果: 发现机制造假或缺失（退出码 1）{X}")
        return 1
    print(f"{G}{B}结果: 可后验的机制均通过（退出码 0）{X}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
