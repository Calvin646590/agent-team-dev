#!/usr/bin/env python3
"""调度内核自测（ADR-0056）：agent-team/scripts/dag.py + hooks/task-lifecycle.py。

在真实 git 仓库和真实文件上走完整流程。agent 由测试代码扮演，派发 / 启动 / 停止都经过真实 hook 代码。
用法：test_dag.py [测试名...]。退出码：全过 0；任一失败 1。"""
import glob
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types

import harness
from harness import PLUGIN, TMP, check, git, read, result_block, write

LIFECYCLE = os.path.join(PLUGIN, "hooks", "task-lifecycle.py")
SCOPE_GUARD = os.path.join(PLUGIN, "hooks", "files-scope-guard.py")
spec = importlib.util.spec_from_file_location("task_lifecycle", LIFECYCLE)
lifecycle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lifecycle)
dag = lifecycle.dag
dag.SETTLE = 0  # 没有进展时不等待，见 test_crash_races

os.environ.pop("CLAUDE_PROJECT_DIR", None)


class Agent:
    """测试代码扮演的 subagent。space 是它应该写的工作区。"""

    def __init__(self, lab, call, agent_id, cwd):
        self.lab, self.task, self.type, self.id, self.cwd = lab, call["description"], call["subagent_type"], agent_id, cwd
        self.space = cwd if call.get("isolation") else lab.get(self.task).text("workspace")

    def write(self, rel, text="x\n"):
        write(f"{self.space}/{rel}", text)

    def commit(self):
        git(self.cwd, "add", "-A")
        git(self.cwd, "commit", "-qm", "work")

    def say(self, message, again=False, others=()):
        """结束并给出最后一条消息；被退回时返回原因。others 是会话里其他还在跑的后台任务，None 代表旧版本不提供。"""
        tasks = {} if others is None else {"background_tasks": [{"id": self.id, "type": "subagent", "status": "running"}, *others]}
        out = self.lab.hook("SubagentStop", agent_type=self.type, agent_id=self.id, cwd=self.cwd,
                            last_assistant_message=message, stop_hook_active=again, **tasks)
        return out["reason"] if out else None

    def report(self, *outputs, again=False, **extra):
        return self.say(result_block(self.task, outputs, **extra), again)


class Lab:
    AGENTS = {"dev": "src/**", "qa": "test/**", "writer": "content/**", "hr": "docs/**"}

    def __init__(self, kind="development", config="", files=(), sub="", repo=None, agents=None):
        self.repo = repo or tempfile.mkdtemp(dir=TMP)
        self.root = os.path.join(self.repo, sub) if sub else self.repo
        write(f"{self.root}/README.md", f"# demo\n\n## team-config\n```yaml\nkind: {kind}\n{config}\n```\n")
        write(f"{self.root}/.gitignore", ".agent-team/\n.claude/worktrees/\nnode_modules/\n")
        for name, scope in {**self.AGENTS, **(agents or {})}.items():
            write(f"{self.root}/.claude/agents/{name}.md",
                  f"---\nname: {name}\ndescription: {name}\nfiles_scope:\n  write: [\"{scope}\"]\n---\n你是 {name}\n")
        for rel in files:
            write(f"{self.root}/{rel}", "原文\n")
        if kind == "development":
            git(self.repo, "init", "-q", "-b", "main")
            git(self.repo, "add", "-A")
            git(self.repo, "commit", "-qm", "init")
        self.count = 0

    def task(self, task_id, owner="dev", deps=(), extra=""):
        write(f"{self.root}/.agent-team/tasks/{task_id}.md",
              f"---\nid: {task_id}\ntitle: 任务 {task_id}\nowner: {owner}\n"
              f"depends_on: [{', '.join(deps)}]\n{extra}---\n\n说明 {task_id}\n")

    def get(self, task_id):
        return dag.Task(f"{self.root}/.agent-team/tasks/{task_id}.md")

    def dag(self, *argv):
        os.chdir(self.root)
        try:
            return dag.main(list(argv))
        except (dag.Refused, OSError, ValueError) as e:
            return {"error": str(e)}

    def hook(self, event, **payload):
        return lifecycle.HANDLERS[event]({"hook_event_name": event, "cwd": self.root, **payload})

    def launch(self, call, base="HEAD"):
        """照 Claude Code 的做法执行一次 Agent 调用。被守卫拒绝时返回原因。"""
        denied = self.hook("PreToolUse", tool_name="Agent", tool_input=call)
        if denied:
            return denied["hookSpecificOutput"]["permissionDecisionReason"]
        self.count += 1
        agent_id, cwd = f"a{self.count}", self.root
        if call.get("isolation") == "worktree":
            tree = f"{self.repo}/.claude/worktrees/agent-{agent_id}"
            git(self.repo, "worktree", "add", "-q", "-b", f"worktree-agent-{agent_id}", tree, base)
            cwd = os.path.join(tree, os.path.relpath(self.root, self.repo)) if self.root != self.repo else tree
        agent = Agent(self, call, agent_id, cwd)
        agent.context = self.hook("SubagentStart", agent_type=agent.type, agent_id=agent_id, cwd=cwd)
        self.hook("PostToolUse", tool_name="Agent", tool_input=call, tool_response={
            "isAsync": True, "status": "async_launched", "agentId": agent_id})
        return agent

    def work(self, result):
        """把 next 给出的派发都正常做完：每个 agent 写一个以任务命名的文件并回报。"""
        for call in result.get("calls", []):
            agent = self.launch(call)
            folder = {"dev": "src", "qa": "test", "writer": "content", "hr": "docs"}.get(agent.type)
            rel = f"{folder}/{agent.task}.txt" if folder else ".agent-team/candidate.md"
            agent.write(rel, f"{agent.task}\n")
            assert agent.report(rel) is None, agent.task
        return self.dag("next")

    def finish_all(self):
        result = self.dag("next")
        while result.get("action") == "call_agent":
            result = self.work(result)
        return result


def ids(result):
    return [c["description"] for c in result.get("calls", [])]


# ── development ────────────────────────────────────────────


def test_dag_order_and_accept():
    lab = Lab()
    lab.task("04-d", "qa", ["02-b", "03-c"])
    lab.task("02-b", "dev", ["01-a"])
    lab.task("03-c", "qa", ["01-a"])
    lab.task("01-a")
    first = lab.dag("next")
    check("先只启动没有依赖的任务", ids(first) == ["01-a"], first)
    check("给出的参数完整", first["calls"][0]["subagent_type"] == "dev" and first["calls"][0]["isolation"] == "worktree"
          and f"{lab.root}/.agent-team/tasks/01-a.md" in first["calls"][0]["prompt"])
    check("主工作区切到整合分支", git(lab.root, "branch", "--show-current").startswith("agent-team/integration-"))
    second = lab.work(first)
    check("同层任务一次全部给出", ids(second) == ["02-b", "03-c"], second)
    check("提示词列出上游产物", "- src/01-a.txt" in second["calls"][0]["prompt"])
    third = lab.work(second)
    check("依赖全部完成后才启动下游", ids(third) == ["04-d"], third)
    merge = lab.work(third)
    check("全部完成后派 Merger", ids(merge) == ["zz-merge"] and merge["calls"][0]["subagent_type"] == dag.MERGER
          and "isolation" not in merge["calls"][0], merge)
    body = lab.get("zz-merge").body
    check("Merger 拿到整合分支、基线和各任务回报",
          "agent-team/integration-" in body and "基线 main" in body and "src/01-a.txt" in body, body)
    done = lab.work(merge)
    check("最后交给用户", done["action"] == "present" and done["quality"] == "passed", done)
    check("accept 之前 main 不变", git(lab.root, "ls-tree", "-r", "--name-only", "main", "src") == "")
    board = read(f"{lab.root}/.agent-team/tasks/index.md")
    check("看板反映状态", board.count("✅ done") == 5 and "⏳" not in board, board)
    accepted = lab.dag("accept")
    files = git(lab.root, "ls-tree", "-r", "--name-only", "main", "src", "test").split()
    check("accept 合并到 main", accepted.get("merged_into") == "main" and git(lab.root, "branch", "--show-current") == "main"
          and files == ["src/01-a.txt", "src/02-b.txt", "test/03-c.txt", "test/04-d.txt"], (accepted, files))
    check("accept 清掉 worktree 和分支", "kept" not in accepted and git(lab.root, "branch", "--format=%(refname:short)") == "main"
          and len(git(lab.root, "worktree", "list").splitlines()) == 1)
    check("本轮记录归档，下一轮从空白开始", os.path.isfile(f"{accepted['history']}/tasks/01-a.md")
          and lab.dag("next")["action"] == "plan")
    log = read(f"{lab.root}/.agent-team/log.md").splitlines()
    check("log 逐条带真实时间戳", len(log) > 10 and all(line[0] == "[" and "T" in line[:20] for line in log))


def test_worktree_sees_upstream():
    """有远端时 Claude Code 从 origin 的默认分支建 worktree，上游成果不在里面。"""
    lab = Lab()
    origin = tempfile.mkdtemp(dir=TMP)
    git(origin, "init", "-q", "--bare")
    git(lab.root, "remote", "add", "origin", origin)
    git(lab.root, "push", "-q", "-u", "origin", "main")
    lab.task("01-a")
    lab.task("02-b", deps=["01-a"])
    agent = lab.launch(lab.work(lab.dag("next"))["calls"][0], base="origin/main")
    check("下游 worktree 包含上游成果", os.path.isfile(f"{agent.cwd}/src/01-a.txt"))
    agent.write("src/b.txt")
    agent.commit()
    write(f"{lab.root}/src/late.txt")
    git(lab.root, "add", "-A")
    git(lab.root, "commit", "-qm", "late")
    lab.hook("SubagentStart", agent_type="dev", agent_id=agent.id, cwd=agent.cwd)
    check("恢复旧 agent 不会动它的提交", os.path.isfile(f"{agent.cwd}/src/b.txt")
          and not os.path.exists(f"{agent.cwd}/src/late.txt"))

    git(lab.root, "switch", "-q", "main")
    write(f"{lab.root}/ahead.txt")
    git(lab.root, "add", "-A")
    git(lab.root, "commit", "-qm", "ahead")
    git(lab.root, "push", "-q", "origin", "main")
    git(lab.root, "switch", "-q", "-")
    agent.report("src/b.txt")
    lab.dag("next")
    lab.task("03-c", deps=["01-a"])
    agent = lab.launch(lab.dag("next")["calls"][0], base="origin/main")
    check("远端领先本地时也从整合分支出发", os.path.isfile(f"{agent.cwd}/src/b.txt")
          and not os.path.exists(f"{agent.cwd}/ahead.txt"))


def test_parallel_conflict():
    lab = Lab(files=["src/shared.txt"])
    lab.task("01-a")
    lab.task("02-b")
    a, b = [lab.launch(c) for c in lab.dag("next")["calls"]]
    a.write("src/shared.txt", "甲\n")
    b.write("src/shared.txt", "乙\n")
    check("并行 agent 都能正常回报", a.report("src/shared.txt") is None and b.report("src/shared.txt") is None)
    result = lab.dag("next")
    check("后合并者冲突 → 自动重试", ids(result) == ["02-b"] and lab.get("02-b").attempts == 2
          and [f["status"] for f in result["finished"]] == ["done", "pending"], result)
    check("重试时告知冲突原因", "src/shared.txt" in result["calls"][0]["prompt"].split("失败的原因")[1])
    check("冲突没有弄脏主工作区", git(lab.root, "status", "--porcelain") == "")
    again = lab.launch(result["calls"][0])
    check("重试的工作区包含对方版本", read(f"{again.cwd}/src/shared.txt") == "甲\n")
    again.write("src/shared.txt", "甲乙\n")
    again.report("src/shared.txt")
    check("重做后合并成功", ids(lab.dag("next")) == ["zz-merge"] and read(f"{lab.root}/src/shared.txt") == "甲乙\n")


def test_scope_covers_bash():
    """Bash 写入不经过 Write 守卫；合并前按 git 里的真实改动复核。"""
    for strict in (True, False):
        lab = Lab(config="files_scope_enforcement: strict" if strict else "")
        lab.task("01-a")
        agent = lab.launch(lab.dag("next")["calls"][0])
        agent.write("src/ok.txt")
        agent.write("evil.txt")
        agent.commit()
        reason = agent.report("src/ok.txt")
        if not strict:
            check("advisory：不拦截", reason is None)
            continue
        check("strict：提交了越界文件 → 退回", reason and "evil.txt" in reason and "files_scope" in reason, reason)
        agent.report("src/ok.txt", again=True)
        result = lab.dag("next")
        check("strict：坚持越界 → 不合并并重试", result["finished"][0]["status"] == "pending"
              and not os.path.exists(f"{lab.root}/evil.txt"), result)
        retry = lab.launch(result["calls"][0])
        retry.write("src/ok.txt")
        retry.commit()
        git(retry.cwd, "rm", "-q", "README.md")
        git(retry.cwd, "commit", "-qm", "rm")
        check("strict：越界删除也算", "README.md" in (retry.report("src/ok.txt") or ""))


def test_scope_side_doors():
    """strict 的两条旁路：把范围外的文件改名搬进来；暂存了却不声明。"""
    strict = "files_scope_enforcement: strict"
    lab = Lab(config=strict, files=["docs/secret.md"])
    lab.task("01-a")
    agent = lab.launch(lab.dag("next")["calls"][0])
    os.makedirs(f"{agent.cwd}/src")
    git(agent.cwd, "mv", "docs/secret.md", "src/secret.md")
    agent.commit()
    reason = agent.report("src/secret.md") or ""
    check("改名搬走范围外的文件 → 算越界删除", "docs/secret.md" in reason, reason)

    lab = Lab(config=strict)
    lab.task("01-a")
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.write("src/ok.txt")
    agent.write("evil.txt")
    git(agent.cwd, "add", "-A")
    check("暂存却没声明 → 退回", "evil.txt" in (agent.report("src/ok.txt") or ""))
    agent.report("src/ok.txt", again=True)
    result = lab.dag("next")
    check("坚持不声明 → 只合并声明的文件", os.path.isfile(f"{lab.root}/src/ok.txt")
          and not os.path.exists(f"{lab.root}/evil.txt") and result["finished"][0].get("undeclared") == ["evil.txt"], result)


def test_uncommitted_outputs():
    lab = Lab()
    lab.task("01-a")
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.write("src/a.txt")
    agent.write("src/extra.txt")
    agent.write("node_modules/x/index.js")
    reason = agent.report("src/a.txt")
    check("漏报的改动 → 退回一次", reason and "src/extra.txt" in reason and "node_modules" not in reason, reason)
    check("补报后通过", agent.report("src/a.txt", "src/extra.txt", again=True) is None)
    lab.dag("next")
    check("agent 忘了提交也会合并", os.path.isfile(f"{lab.root}/src/extra.txt")
          and git(lab.root, "status", "--porcelain") == "")

    lab = Lab()
    lab.task("01-a")
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.write("src/a.txt")
    agent.write("src/tmp.log")
    agent.report("src/a.txt", again=True)
    result = lab.dag("next")
    check("坚持漏报 → 合并声明的部分并提示", result["finished"][0].get("undeclared") == ["src/tmp.log"]
          and not os.path.exists(f"{lab.root}/src/tmp.log"), result)
    lab.finish_all()
    tree = agent.cwd
    check("accept 保留有遗留文件的 worktree 并报告", lab.dag("accept").get("kept") == [tree] and os.path.isdir(tree))


def test_no_change_agent():
    """没有改动的 worktree 会被 Claude Code 自动移除。"""
    lab = Lab(files=["src/old.txt"])
    lab.task("01-a")
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.report(notes=["只是检查"], next_steps=["无"])
    git(lab.root, "worktree", "remove", agent.cwd)
    result = lab.dag("next")
    check("没有产出也能完成", result["finished"][0]["status"] == "done" and lab.get("01-a").notes == ["只是检查"], result)


def test_checkout_problems():
    lab = Lab(files=["src/a.txt"])
    lab.task("01-a")
    write(f"{lab.root}/src/a.txt", "没提交\n")
    result = lab.dag("next")
    check("有未提交改动 → 先处理，不启动", result["action"] == "fix" and lab.get("01-a").status == "pending", result)
    git(lab.root, "checkout", "-q", "--", ".")
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.write("src/b.txt")
    agent.report("src/b.txt")
    integration = git(lab.root, "branch", "--show-current")
    git(lab.root, "switch", "-q", "main")
    result = lab.dag("next")
    check("离开整合分支 → 提示切回，不消耗重试", result["action"] == "fix" and integration in result["problems"][0]
          and lab.get("01-a").attempts == 1 and lab.get("01-a").status == "in_progress", result)
    git(lab.root, "switch", "-q", integration)
    write(f"{lab.root}/src/b.txt", "未跟踪的同名文件\n")
    check("合并受阻但不是 agent 的错 → 报错，不消耗重试", "error" in lab.dag("next")
          and lab.get("01-a").status == "in_progress")
    os.remove(f"{lab.root}/src/b.txt")
    check("处理后继续", ids(lab.dag("next")) == ["zz-merge"])

    empty = Lab("content", "isolation: git-worktree")
    empty.task("01-a")
    check("不是 git 仓库 → 说明原因", "git 仓库" in empty.dag("next")["problems"][0])


def test_accept_when_base_moved():
    for clash in (False, True):
        lab = Lab(files=["src/a.txt"])
        lab.task("01-a")
        agent = lab.launch(lab.dag("next")["calls"][0])
        agent.write("src/a.txt", "团队\n")
        agent.report("src/a.txt")
        lab.finish_all()
        integration = git(lab.root, "branch", "--show-current")
        git(lab.root, "switch", "-q", "main")
        write(f"{lab.root}/src/{'a' if clash else 'other'}.txt", "用户\n")
        git(lab.root, "add", "-A")
        git(lab.root, "commit", "-qm", "user")
        git(lab.root, "switch", "-q", integration)
        result = lab.dag("accept")
        if clash:
            check("main 有冲突的新提交 → 拒绝并回到整合分支", "src/a.txt" in result.get("error", "")
                  and git(lab.root, "branch", "--show-current") == integration
                  and git(lab.root, "status", "--porcelain") == "" and os.path.isdir(f"{lab.root}/.agent-team/tasks"), result)
        else:
            check("main 有不冲突的新提交 → 正常合并", read(f"{lab.root}/src/other.txt") == "用户\n"
                  and read(f"{lab.root}/src/a.txt") == "团队\n", result)


def test_reject_development():
    lab = Lab()
    lab.task("01-a")
    lab.finish_all()
    result = lab.dag("reject")
    check("reject 回到原分支并清理", git(lab.root, "branch", "--format=%(refname:short)") == "main"
          and not os.path.exists(f"{lab.root}/src/01-a.txt") and len(git(lab.root, "worktree", "list").splitlines()) == 1
          and os.path.isfile(f"{result['history']}/tasks/01-a.md"), result)


def test_rounds_in_same_second():
    """同一秒内结束两轮，归档不能撞名。"""
    class Frozen(dag.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2027, 1, 1, 12, 30, 45, tzinfo=tz)
    dag.datetime = Frozen
    lab = Lab()
    closed = []
    for task_id in ("01-a", "02-b"):
        lab.task(task_id)
        lab.finish_all()
        closed.append(lab.dag("reject"))
    check("两轮各有归档", [os.path.basename(c.get("history", "")) for c in closed] == ["20270101-123045", "20270101-123045-2"]
          and os.path.isfile(f"{closed[1]['history']}/tasks/02-b.md"), closed)


def test_integration_branch_blocked():
    """用户有名为 agent-team 的分支时，建不了 agent-team/integration-*。"""
    lab = Lab()
    git(lab.root, "branch", "agent-team")
    lab.task("01-a")
    check("建不了整合分支 → 说明原因", "agent-team" in lab.dag("next").get("error", ""))
    git(lab.root, "branch", "-m", "agent-team", "other")
    check("处理后直接继续，不用 reject", ids(lab.dag("next")) == ["01-a"] and lab.get("01-a").attempts == 1)


def test_project_in_subfolder():
    """项目是 monorepo 里的子目录。"""
    lab = Lab(config="files_scope_enforcement: strict", sub="pkg/app")
    lab.task("01-a")
    lab.task("02-b", deps=["01-a"])
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.write("src/a.txt")
    write(f"{lab.repo}/.claude/worktrees/agent-a1/outside.txt")
    agent.commit()
    check("改到子项目以外 → 退回", "../../outside.txt" in (agent.report("src/a.txt") or ""))
    git(agent.cwd, "rm", "-q", "../../outside.txt")
    git(agent.cwd, "commit", "-qm", "undo")
    agent.report("src/a.txt", again=True)
    result = lab.dag("next")
    check("子目录项目正常推进", ids(result) == ["02-b"] and os.path.isfile(f"{lab.root}/src/a.txt"), result)


# ── 回报、重试与用户决定 ────────────────────────────────────


def test_report_validation():
    lab = Lab()
    lab.task("01-a")
    lab.task("02-b")
    a, b = [lab.launch(c) for c in lab.dag("next")["calls"]]
    for label, message in {"没有结果块": "做完了", "不是 JSON": "```agent-team-result\n{oops\n```",
                           "任务名不对": result_block("99-x"), "质量值非法": result_block("01-a", quality="great"),
                           "outputs 不是列表": "```agent-team-result\n" + json.dumps(
                               {"task": "01-a", "outputs": "a", "quality": "passed"}) + "\n```"}.items():
        reason = a.say(message)
        check(f"{label} → 退回并给出格式", reason and "```agent-team-result" in reason, reason)
    for label, output in {"产出不存在": "src/none.txt", "产出在工作区外": "../x.txt", "绝对路径在工作区外": "/etc/hosts",
                          "空路径": ""}.items():
        reason = a.report(output)
        check(f"{label} → 退回", reason and "产出" in reason, reason)
    os.makedirs(f"{a.cwd}/src")
    os.symlink("/etc", f"{a.cwd}/src/link")
    check("经符号链接指到外面 → 退回", "不在工作区内" in (a.report("src/link/hosts") or ""))
    os.remove(f"{a.cwd}/src/link")
    check("退回期间没有写入任务状态", lab.get("01-a").quality == "pending" and lab.dag("next")["action"] == "wait")
    a.write("src/a.txt")
    b.write("src/b.txt")
    check("绝对路径写法也接受", a.report(f"{a.cwd}/src/a.txt") is None and lab.get("01-a").files == ["src/a.txt"])
    b.report("src/b.txt", quality="failed", notes=["第一行\n\"引号\": #井号", "二"])
    check("质量与备注原样保存", lab.get("02-b").quality == "failed"
          and lab.get("02-b").notes == ["第一行\n\"引号\": #井号", "二"], lab.get("02-b").notes)
    result = lab.dag("next")
    check("自评 failed 仍算完成，交 Merger 呈现", ids(result) == ["zz-merge"]
          and "自评 failed" in lab.get("zz-merge").body, result)


def test_retry_and_escalate():
    lab = Lab(config="retry:\n  max_attempts: 2")
    lab.task("01-a")
    lab.task("02-b", "qa", ["01-a"])
    result = lab.dag("next")
    for attempt in (1, 2):
        agent = lab.launch(result["calls"][0])
        check(f"第 {attempt} 次：不合格先退回", agent.report("src/none.txt") is not None)
        agent.report("src/none.txt", again=True)
        result = lab.dag("next")
        if attempt == 1:
            check("失败后自动重试并附上原因", ids(result) == ["01-a"] and "src/none.txt" in result["calls"][0]["prompt"], result)
    check("次数用尽 → 升级给用户，列出受阻下游", result["action"] == "escalate" and result["blocked"] == ["02-b"]
          and result["failed"][0]["id"] == "01-a" and "src/none.txt" in result["failed"][0]["error"], result)
    result = lab.dag("assign", "01-a", "qa")
    check("换人不清零次数", lab.get("01-a").attempts == 3 and result["calls"][0]["subagent_type"] == "qa", result)
    result = lab.dag("fail", "01-a", "agent", "崩溃")
    check("fail 记录原因", result["action"] == "escalate" and result["failed"][0]["error"] == "agent 崩溃", result)
    result = lab.dag("retry", "01-a")
    check("retry 清零次数", lab.get("01-a").attempts == 1 and ids(result) == ["01-a"], result)
    lab.launch(result["calls"][0])
    result = lab.dag("fail", "01-a", "没有回报")
    check("还有次数时 fail 直接重派", ids(result) == ["01-a"] and result["finished"][0]["error"] == "没有回报", result)
    lab.launch(result["calls"][0])
    lab.dag("fail", "01-a", "又失败")
    result = lab.dag("skip", "01-a")
    check("skip 后下游继续", ids(result) == ["02-b"], result)
    check("不存在 / 未进行 / 已完成的任务不能改", all("error" in lab.dag(*c) for c in
          [("fail", "01-a", "x"), ("retry", "99"), ("fail", "99", "x"), ("nope",), (), ("next", "x"), ("accept", "x")]))
    result = lab.work(result)
    check("已完成的任务不能重置", "error" in lab.dag("retry", "02-b") and lab.get("02-b").status == "done")
    check("候选说明里标出跳过的任务", "已跳过" in lab.get("zz-merge").body)


def test_dead_agents():
    """agent 启动失败、中途崩溃、结束却没回报：由 hook 记为失败，next 直接带着原因重派，不会一直等。"""
    lab = Lab("content", config="retry:\n  max_attempts: 9")
    lab.task("01-a", "writer")
    lab.task("02-b", "writer")

    def tool_event(event, call, **extra):
        lab.hook(event, tool_name="Agent", tool_input=call, **extra)

    def redo(result, reason):
        """01-a 重派并带上原因，02-b 不受影响。"""
        return ids(result) == ["01-a"] and reason in result["calls"][0]["prompt"] and lab.get("02-b").attempts == 1
    first, second = lab.dag("next")["calls"]
    b = lab.launch(second)
    tool_event("PreToolUse", first)
    tool_event("PostToolUseFailure", first, error="Agent type 'writer' not found")
    result = lab.dag("next")
    check("启动失败 → 重派", redo(result, "not found"), result)

    call = result["calls"][0]
    a = lab.launch(call)
    lab.hook("StopFailure", agent_type="writer", agent_id=a.id, cwd=a.cwd, error="overloaded", last_assistant_message="API Error: 529")
    result = lab.dag("next")
    check("后台中途崩溃 → 只重派它自己的任务", redo(result, "529"), result)

    a = lab.launch(result["calls"][0])
    check("没有结果块 → 先退回一次", "结果块" in (a.say("做完了") or ""))
    a.say("真的做完了", again=True, others=[{"id": b.id, "type": "subagent"}])
    result = lab.dag("next")
    check("后台结束仍没有结果块 → 重派", redo(result, "结果块"), result)

    call = result["calls"][0]
    tool_event("PreToolUse", call)
    lab.hook("SubagentStart", agent_type="writer", agent_id="fg", cwd=lab.root)
    lab.hook("SubagentStop", agent_type="writer", agent_id="fg", cwd=lab.root, last_assistant_message="好了", stop_hook_active=True, background_tasks=[])
    tool_event("PostToolUse", call, tool_response={"status": "completed", "agentId": "fg"})
    result = lab.dag("next")
    check("前台结束仍没有结果块 → 重派", redo(result, "结果块"), result)

    a = lab.launch(result["calls"][0])
    look = {"subagent_type": "Explore", "prompt": f"看看 {lab.get('01-a').path}"}
    tool_event("PostToolUse", look, tool_response={"status": "completed", "agentId": "e"})
    tool_event("PostToolUseFailure", look, error="x")
    tool_event("PostToolUse", {"subagent_type": "writer", "prompt": "修个小问题"}, tool_response={"status": "completed", "agentId": "w"})
    tool_event("PostToolUse", result["calls"][0], tool_response="看不懂的返回")
    lab.hook("StopFailure", error="overloaded")
    lab.hook("StopFailure", agent_type="writer", agent_id="w", error="overloaded")
    check("无关 agent 或主会话出错 → 继续等", lab.dag("next").get("running") == ["01-a", "02-b"])
    a.write("content/a.md")
    a.report("content/a.md")
    lab.hook("StopFailure", agent_type="writer", agent_id=a.id, cwd=a.cwd, error="overloaded")
    b.write("content/b.md")
    b.report("content/b.md")
    result = lab.dag("next")
    check("已经回报的不受影响", [f["status"] for f in result["finished"]] == ["done", "done"], result)


def test_agent_waits_for_its_own_work():
    """后台 agent 停下可能只是在等自己启动的命令，跑完会被唤醒再回报，不能当成结束。
    列表是整个会话的，分不清命令是谁启动的，所以继续等并提示怎么分辨。"""
    lab = Lab("content")
    shell = {"id": "b1", "type": "shell", "status": "running"}
    for task_id, others in (("01-a", [shell]), ("02-b", None)):
        label = "后台命令在跑" if others else "旧版本不提供后台任务列表"
        lab.task(task_id, "writer")
        agent = lab.launch(lab.dag("next")["calls"][0])
        check(f"{label} → 退回时说明可以等", "唤醒" in (agent.say("等测试跑完", others=others) or ""))
        agent.say("还在等", again=True, others=others)
        result = lab.dag("next")
        check(f"{label} → 不判失败，提示怎么分辨", result["action"] == "wait" and task_id in result["hint"] and lab.get(task_id).attempts == 1, result)
        lab.hook("SubagentStart", agent_type="writer", agent_id=agent.id)
        check("被唤醒 → 不再提示", task_id not in lab.dag("next")["hint"])
        agent.write(f"content/{task_id}.md")
        check("跑完后照常回报", agent.report(f"content/{task_id}.md") is None and lab.get(task_id).quality == "passed")
    lab.task("03-c", "writer")
    agent = lab.launch(lab.dag("next")["calls"][0])
    for others in ([shell], []):
        agent.say("等测试跑完", again=True, others=others)
    check("醒来后仍没有结果、也没有命令在跑 → 重派", lab.dag("next").get("calls") and lab.get("03-c").attempts == 2)

    call = dag.dispatch_call(dag.Project(lab.root), lab.get("03-c"))
    lab.hook("PreToolUse", tool_name="Agent", tool_input=call)
    lab.hook("SubagentStart", agent_type="writer", agent_id="fg")
    lab.hook("SubagentStop", agent_type="writer", agent_id="fg", last_assistant_message="等", stop_hook_active=True, background_tasks=[shell])
    lab.hook("PostToolUse", tool_name="Agent", tool_input=call, tool_response={"status": "completed", "agentId": "fg"})
    check("前台 agent 返回就是结束，它的后台命令已随之终止 → 重派", lab.dag("next").get("calls") and lab.get("03-c").attempts == 3)


def test_helper_agents():
    """subagent 默认可以再派 subagent（帮手），而写入守卫只看得到帮手自己的身份。"""
    def ask(lab, helper, prompt="帮我写", **who):
        call = {"prompt": prompt, **({"subagent_type": helper} if helper else {})}
        out = lab.hook("PreToolUse", tool_name="Agent", tool_input=call, **who)
        return out and out["hookSpecificOutput"]["permissionDecision"]
    for kind in ("content", "office"):
        lab = Lab(kind)
        lab.task("01-a", "writer")
        agent = lab.launch(lab.dag("next")["calls"][0])
        me = {"agent_type": "writer", "agent_id": agent.id}
        check(f"{kind}: 执行任务时派会写文件的帮手 → 拦下", [ask(lab, h, **me) for h in ("general-purpose", "qa", "fork", None)] == ["deny"] * 4)
        check(f"{kind}: 只读的帮手可以", ask(lab, "Explore", **me) is None and ask(lab, "Plan", **me) is None)
        check(f"{kind}: 与任务无关的 agent 不受影响", [ask(lab, "general-purpose", agent_type=t, agent_id="z") for t in ("general-purpose", "dev")] == [None] * 2)

    lab = Lab(config="files_scope_enforcement: strict")
    lab.task("01-a", "dev")
    call = lab.dag("next")["calls"][0]
    parent = lab.launch(call)
    task = lab.get("01-a")
    task.set(agent="")  # 前台派发：返回之前不知道是哪个 agent
    task.save()
    me = {"agent_type": "dev", "agent_id": parent.id, "cwd": parent.cwd}
    check("worktree：帮手也被关在同一个 worktree 里 → 都可以", [ask(lab, h, call["prompt"], **me) for h in ("general-purpose", "dev", "qa")] == [None] * 3)
    lab.hook("SubagentStart", agent_type="dev", agent_id="helper", cwd=parent.cwd)
    said = lab.hook("SubagentStop", agent_type="dev", agent_id="helper", cwd=parent.cwd, last_assistant_message=result_block("01-a", []), stop_hook_active=False)
    lab.hook("PostToolUse", tool_name="Agent", tool_input=call, tool_response={"status": "completed", "agentId": "helper"}, **me)
    check("同类型的帮手结束 → 不当成任务的回报，也不算失败", said is None and lab.get("01-a").quality == "pending" and lab.get("01-a").attempts == 1
          and lab.get("01-a").status == "in_progress", lab.get("01-a").raw("status"))
    parent.write("src/a.js")
    parent.commit()
    check("派帮手的 agent 照常回报", parent.report("src/a.js") is None and lab.get("01-a").quality == "passed")

    lab = Lab("content", config="files_scope_enforcement: strict")
    write(f"{lab.root}/.claude/agents/free.md", "---\nname: free\ndescription: 没有声明写入范围\n---\n")
    check("strict：没有任务时，也不能派没声明范围的帮手代写", [ask(lab, h, agent_type="dev", agent_id="y") for h in ("general-purpose", "free", "qa", "Explore")]
          == ["deny", "deny", None, None])
    check("strict：自己没声明范围的不受影响", ask(lab, "general-purpose", agent_type="free", agent_id="y") is None)
    lab.task("01-a", "writer")
    call = lab.dag("next")["calls"][0]
    lab.launch(call)
    check("无关的 agent 重复派发任务 → 照常拦下", ask(lab, "writer", call["prompt"], agent_type="free", agent_id="y") == "deny")


def test_crash_races():
    """运行时不等 StopFailure hook：出错通知可能先到主会话，也可能在记下对应关系之前 agent 就崩了。"""
    lab = Lab("content")
    lab.task("01-a", "writer")
    a = lab.launch(lab.dag("next")["calls"][0])

    def crash(agent_id):
        lab.hook("StopFailure", agent_type="writer", agent_id=agent_id, cwd=lab.root, error="x", last_assistant_message="API Error: 529")
    dag.SETTLE = 10
    late = threading.Timer(0.5, crash, [a.id])
    late.start()
    started = time.monotonic()
    result = lab.dag("next")
    late.join()
    check("通知先到、失败后记 → next 稍等后给出重派", ids(result) == ["01-a"] and "529" in result["calls"][0]["prompt"], result)
    check("记下后立刻继续，不等满时限", time.monotonic() - started < 5)

    call = result["calls"][0]
    lab.hook("PreToolUse", tool_name="Agent", tool_input=call)
    lab.hook("SubagentStart", agent_type="writer", agent_id="fast", cwd=lab.root)
    crash("fast")
    lab.hook("PostToolUse", tool_name="Agent", tool_input=call, tool_response={"isAsync": True, "status": "async_launched", "agentId": "fast"})
    dag.SETTLE = 0
    result = lab.dag("next")
    check("崩得比登记还快 → 照样记为失败", ids(result) == ["01-a"] and lab.get("01-a").attempts == 3, result)


def test_idempotent_next():
    lab = Lab()
    lab.task("01-a")
    first, second = lab.dag("next"), lab.dag("next")
    check("重复 next 不重复计数，参数不变", first["calls"] == second["calls"] and lab.get("01-a").attempts == 1)
    check("一直没有派发记录 → 提醒 hook 可能没运行", "warning" not in first and "hook" in second["warning"])
    lab.launch(second["calls"][0])
    check("派发后变为等待", lab.dag("next") == {"progress": "0/1", "action": "wait", "running": ["01-a"],
                                                 "hint": lab.dag("next")["hint"]})


def test_dispatch_guard():
    lab = Lab()
    lab.task("01-a")
    lab.task("02-b", deps=["01-a"])
    path = f"{lab.root}/.agent-team/tasks/01-a.md"
    early = {"description": "x", "subagent_type": "dev", "prompt": f"做 {path}", "isolation": "worktree"}
    check("没启动就派 → 拒绝", "没有启动" in lab.launch(early))
    call = lab.dag("next")["calls"][0]
    for label, change in {"owner 不对": {"subagent_type": "qa"}, "漏了 worktree": {"isolation": None}}.items():
        if label == "owner 不对":
            lab.task("09-z", "qa", ["02-b"])
        check(f"{label} → 拒绝", isinstance(lab.launch({**call, **change}), str))
    check("依赖没完成的任务 → 拒绝", "没有启动" in lab.launch({**call, "prompt": call["prompt"].replace("01-a.md", "02-b.md")}))
    check("自行派 Merger → 拒绝", "Merger" in lab.launch({"description": "m", "subagent_type": dag.MERGER, "prompt": "合并"}))
    check("无关 agent 不干预", lab.hook("PreToolUse", tool_input={"subagent_type": "Explore", "prompt": f"看看 {path}"}) is None
          and lab.hook("PreToolUse", tool_input={"subagent_type": "dev", "prompt": "修个小问题"}) is None)
    agent = lab.launch(call)
    check("按参数派发 → 放行", isinstance(agent, Agent), agent)
    check("重复派发 → 拒绝", "已经派发过" in lab.launch(call))
    check("无关 agent 结束不受影响", lab.hook("SubagentStop", agent_type="Explore", agent_id="z",
                                             last_assistant_message="好") is None)
    plain = tempfile.mkdtemp(dir=TMP)
    done = subprocess.run([sys.executable, LIFECYCLE], text=True, capture_output=True, input=json.dumps(
        {"hook_event_name": "SubagentStop", "cwd": plain, "agent_type": "dev", "agent_id": "z"}))
    check("不是 agent-team 项目 → 静默放行，不留文件", (done.returncode, done.stdout, done.stderr) == (0, "", "")
          and not os.listdir(plain), done)


def test_step_approval():
    """只有 next / fail 免授权；需要用户决定的命令和任何夹带都不放行，子 agent 一律拒绝。"""
    script = f"{PLUGIN}/scripts/dag.py"

    def approved(command, **extra):
        out = lifecycle.approve_step({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": TMP, **extra})
        return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "allow"
    for args in ("next", "fail 01-a '崩溃: $HOME 不展开'", 'fail 01-a "没有回报；超时"'):
        check(f"放行 {args}", approved(f'python3 "{script}" {args}'))
    check("路径不加引号也放行", approved(f"python3 {script} next"))
    for args in ("accept", "accept --force", "reject", "retry 01-a", "skip 01-a", "assign 01-a dev", "next; rm -rf x", "next && id", "next > /etc/x", "next\nid", "skip $(id)",
                 'fail 01-a "$(id)"', 'fail 01-a "`id`"', 'fail 01-a "a" "$(id)"', "fail 01-a 'a'$(id)", "skip 01-a|id"):
        check(f"不放行 {args!r}", not approved(f'python3 "{script}" {args}'))
    check("不放行别处的同名脚本", not approved('python3 "/tmp/scripts/dag.py" next') and not approved(f'cd /tmp && python3 "{script}" next'))
    for policy, expected in (("require-review", False), ("auto-apply", True)):
        root = Lab(config=f"apply_policy: {policy}").root
        check(f"{policy}: accept 免授权 = {expected}", approved(f'python3 "{script}" accept', cwd=root) is expected
              and not approved(f'python3 "{script}" accept --force', cwd=root))
    check("plan 模式不放行", not approved(f'python3 "{script}" next', permission_mode="plan"))
    for args in ("next", "accept --force"):
        out = lifecycle.approve_step({"tool_name": "Bash", "tool_input": {"command": f'cd /tmp; python3 "{script}" {args}'},
                                      "agent_id": "a1", "agent_type": "dev"})
        check(f"子 agent 运行 {args} → 拒绝", bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "deny", out)


def test_definition_problems():
    def problems(*tasks):
        lab = Lab()
        for args in tasks:
            lab.task(*args)
        result = lab.dag("next")
        return "；".join(result.get("problems", [])) if result["action"] == "fix" else str(result)
    check("循环依赖", "01-a → 02-b → 01-a" in problems(("01-a", "dev", ["02-b"]), ("02-b", "dev", ["01-a"])))
    check("自依赖", "01-a → 01-a" in problems(("01-a", "dev", ["01-a"])))
    check("依赖不存在", "99-x 不存在" in problems(("01-a", "dev", ["99-x"])))
    check("owner 没有定义", "ghost" in problems(("01-a", "ghost")))
    check("未知状态", "doing" in problems(("01-a", "dev", [], "status: doing\n")))
    lab = Lab()
    lab.task("01-a")
    os.rename(lab.get("01-a").path, lab.get("01-b").path)
    check("id 与文件名不一致", "01-b" in lab.dag("next")["problems"][0])
    check("没有任务 → 提示拆任务", Lab().dag("next")["action"] == "plan")
    os.chdir(tempfile.mkdtemp(dir=TMP))
    done = subprocess.run([sys.executable, f"{PLUGIN}/scripts/dag.py", "next"], capture_output=True, text=True)
    check("不在项目里 → 退出码 1 和说明", done.returncode == 1 and "team-config" in json.loads(done.stdout)["error"], done)


def test_frontmatter_roundtrip():
    lab = Lab()
    write(lab.get("01-a").path, '---\n# 注释\nid: 01-a\ntitle: "含: 冒号 # 和井号"   # 尾注\nowner: dev # 谁\n'
                                "depends_on:\n  # 说明\n  - 02-b  # 上游\nstatus: pending          # pending|done\n"
                                "attempts: 0\noutputs: []              # 产出\ncustom:\n  a: 1\n"
                                "quality_gate:\n  status: pending\n  notes: []\n---\n\n正文 --- 不动\n---\n")
    lab.task("02-b")
    task = lab.get("01-a")
    check("解析带注释的手写 frontmatter", (task.text("title"), task.owner, task.deps, task.status)
          == ("含: 冒号 # 和井号", "dev", ["02-b"], "pending"))
    task.report("passed", ["a b.md", "中文.md", "true", "- x"], ["多\n行"])
    task.save()
    again = lab.get("01-a")
    check("写回后再读一致", again.items("outputs") == ["a b.md", "中文.md", "true", "- x"] and again.notes == ["多\n行"]
          and again.text("title") == task.text("title") and again.raw("custom") == "\n  a: 1"
          and again.body == "\n正文 --- 不动\n---\n")
    try:
        import yaml
        front = yaml.safe_load(read(again.path).split("\n---\n")[0][4:])
        check("写回的是合法 YAML", front["outputs"] == ["a b.md", "中文.md", "true", "- x"] and front["quality_gate"]["notes"] == ["多\n行"])
    except ImportError:
        pass
    write(task.path, read(task.path).replace("\n", "\r\n"))
    check("CRLF 文件可用", lab.get("01-a").owner == "dev" and lab.get("01-a").deps == ["02-b"])


def test_concurrent_reports():
    """同一波 agent 同时结束，真实进程并发写状态。"""
    lab = Lab()
    for i in range(8):
        lab.task(f"{i:02}-t")
    agents = [lab.launch(c) for c in lab.dag("next")["calls"]]
    procs = []
    for a in agents:
        a.write(f"src/{a.task}.txt")
        procs.append(subprocess.Popen([sys.executable, LIFECYCLE], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True))
    for a, proc in zip(agents, procs):
        proc.stdin.write(json.dumps({"hook_event_name": "SubagentStop", "cwd": a.cwd, "agent_type": a.type, "agent_id": a.id,
                                     "last_assistant_message": result_block(a.task, [f"src/{a.task}.txt"])}))
        proc.stdin.close()
    check("全部回报都没丢", [p.wait() for p in procs] == [0] * 8 and all(p.stdout.read() == "" for p in procs)
          and all(lab.get(a.task).quality == "passed" for a in agents))
    for p in procs:
        p.stdout.close()
    result = lab.dag("next")
    check("一次 next 收下整波", len(result["finished"]) == 8 and ids(result) == ["zz-merge"], result)


def test_task_added_after_merge():
    lab = Lab()
    lab.task("01-a")
    check("候选就绪", lab.finish_all()["action"] == "present")
    lab.task("02-fix", deps=["01-a"])
    check("加了任务后旧候选不能 accept", "error" in lab.dag("accept"))
    result = lab.dag("next")
    check("返工任务照常启动", ids(result) == ["02-fix"], result)
    result = lab.work(result)
    check("返工后重新收尾", ids(result) == ["zz-merge"] and "02-fix" in lab.get("zz-merge").body, result)
    for call in result["calls"]:
        agent = lab.launch(call)
        agent.write(".agent-team/candidate.md", "测试没过\n")
        agent.report(".agent-team/candidate.md", quality="failed", notes=["npm test exit 1"])
    result = lab.dag("next")
    check("质量不通过 → 需要 --force", result["quality"] == "failed" and "failed" in lab.dag("accept")["error"])
    check("用户接受风险后可以 accept", lab.dag("accept", "--force").get("merged_into") == "main")


# ── content / office ───────────────────────────────────────


def test_directory_fork():
    lab = Lab("content", files=["content/old.md", "node_modules/big.js"])
    lab.task("01-draft", "writer")
    lab.task("02-edit", "writer", ["01-draft"])
    first = lab.dag("next")
    agent = lab.launch(first["calls"][0])
    check("fork 是项目副本", "isolation" not in first["calls"][0] and agent.space == f"{lab.root}/.agent-team/forks/writer-01-draft"
          and agent.space in first["calls"][0]["prompt"] and read(f"{agent.space}/content/old.md") == "原文\n"
          and not any(os.path.exists(f"{agent.space}/{n}") for n in ("node_modules", ".agent-team", ".git")))
    agent.write("content/new.md", "新\n")
    agent.write("content/old.md", "改\n")
    agent.write("content/stray.md")
    reason = agent.report("content/new.md", "content/old.md")
    check("fork 里漏报的改动 → 退回", reason and "content/stray.md" in reason and "README" not in reason, reason)
    os.remove(f"{agent.space}/content/stray.md")
    agent.write("content/empty.md", "")
    check("空文件不算产出", "空文件" in (agent.report("content/new.md", "content/old.md", "content/empty.md") or ""))
    os.remove(f"{agent.space}/content/empty.md")
    check("带 fork 前缀的写法也接受", agent.report(".agent-team/forks/writer-01-draft/content/new.md", "content/old.md") is None
          and lab.get("01-draft").files == ["content/new.md", "content/old.md"])
    second = lab.launch(lab.dag("next")["calls"][0])
    check("下游 fork 含上游成果", read(f"{second.space}/content/new.md") == "新\n" and read(f"{second.space}/content/old.md") == "改\n")
    second.write("content/new.md", "定稿\n")
    check("沿用上游文件不算漏报", second.report("content/new.md") is None)
    lab.finish_all()
    check("accept 之前主工作区不变", not os.path.exists(f"{lab.root}/content/new.md") and read(f"{lab.root}/content/old.md") == "原文\n")
    result = lab.dag("accept")
    check("accept 覆盖并备份旧版", read(f"{lab.root}/content/new.md") == "定稿\n" and read(f"{lab.root}/content/old.md") == "改\n"
          and read(f"{result['backup']}/content/old.md") == "原文\n" and result["applied"] == ["content/new.md", "content/old.md"], result)
    check("accept 后清掉 forks", not os.path.exists(f"{lab.root}/.agent-team/forks"))


def test_fork_conflict_and_safety():
    lab = Lab("content")
    lab.task("01-a", "writer")
    lab.task("02-b", "writer")
    a, b = [lab.launch(c) for c in lab.dag("next")["calls"]]
    a.write("content/x.md", "甲\n")
    b.write("content/x.md", "乙\n")
    a.report("content/x.md")
    lab.dag("next")
    reason = b.report("content/x.md")
    check("并行任务写同一文件 → 退回", reason and "01-a" in reason, reason)
    b.report("content/x.md", again=True)
    result = lab.dag("next")
    retry = lab.launch(result["calls"][0])
    check("重试的 fork 里是对方版本", read(f"{retry.space}/content/x.md") == "甲\n" and lab.get("02-b").attempts == 2)
    check("上一次的 fork 保留", retry.space != b.space and read(f"{b.space}/content/x.md") == "乙\n")
    retry.write("content/x.md", "甲乙\n")
    check("在对方版本上改 → 通过", retry.report("content/x.md") is None)
    lab.finish_all()

    os.makedirs(f"{lab.root}/content")
    write(f"{lab.root}/content/x.md", "用户中途写的\n")
    check("主工作区同名文件中途被改 → 需要确认", "content/x.md" in lab.dag("accept").get("error", ""))
    outside = tempfile.mkdtemp(dir=TMP)
    shutil.rmtree(f"{lab.root}/content")
    os.symlink(outside, f"{lab.root}/content")
    check("目标途经符号链接 → 拒绝，且什么都没写", "符号链接" in lab.dag("accept", "--force").get("error", "") and not os.listdir(outside))
    os.remove(f"{lab.root}/content")
    check("恢复后可以 accept", read(f"{lab.root}/content/x.md") == "甲乙\n" if lab.dag("accept").get("applied") else False)

    lab = Lab("research")
    lab.task("01-a", "writer")
    lab.finish_all()
    lab.dag("reject")
    check("reject 丢弃 fork，主工作区不变", not os.path.exists(f"{lab.root}/content")
          and not os.path.exists(f"{lab.root}/.agent-team/forks"))


def test_fork_write_guard():
    lab = Lab("content")
    lab.task("01-a", "writer")

    def denied(target, agent=None, agent_type="writer"):
        done = subprocess.run([sys.executable, SCOPE_GUARD], text=True, capture_output=True, input=json.dumps(
            {"agent_type": agent.type if agent else agent_type, "agent_id": agent.id if agent else "x", "cwd": lab.root,
             "tool_input": {"file_path": target}}))
        assert done.returncode == 0, done.stderr
        return '"deny"' in done.stdout
    check("没有任务时不限制", not denied("content/a.md"))
    agent = lab.launch(lab.dag("next")["calls"][0])
    check("任务期间直接改主工作区 → 拒绝", denied("content/a.md", agent) and denied(f"{lab.root}/README.md", agent))
    check("写自己的 fork → 放行", not denied(f"{agent.space}/content/a.md", agent))
    check("写别人的 fork → 拒绝", denied(f"{lab.root}/.agent-team/forks/writer-09-z/content/a.md", agent))
    lab.task("02-b", "writer")
    other = lab.launch(lab.dag("next")["calls"][0])
    check("同类 agent 并行时也只能写自己的 fork", denied(f"{other.space}/content/a.md", agent)
          and denied(f"{agent.space}/content/a.md", other) and not denied(f"{other.space}/content/a.md", other))
    lab.dag("skip", "02-b")
    check("其他 agent 不受影响", not denied("content/a.md", agent_type="hr"))
    agent.write("content/a.md")
    agent.report("content/a.md")
    merger = lab.launch(lab.dag("next")["calls"][0])
    check("Merger 可以写候选，不能改状态", not denied(f"{lab.root}/.agent-team/candidate.md", merger)
          and denied(f"{lab.root}/.agent-team/run.json", merger))


def test_office():
    lab = Lab("office", "apply_policy: dry-run", files=["docs/a.md"])
    lab.task("01-a", "hr")
    lab.task("02-b", "hr")
    first = lab.dag("next")
    check("office 默认一次一个", ids(first) == ["01-a"] and "isolation" not in first["calls"][0])
    agent = lab.launch(first["calls"][0])
    check("串行期间不启动下一个", lab.dag("next")["action"] == "wait")
    agent.write("docs/mail.md")
    agent.report("docs/mail.md", "external-action: 给新人发欢迎邮件")
    result = lab.dag("next")
    check("前一个完成后轮到下一个", ids(result) == ["02-b"], result)
    lab.work(result)
    lab.finish_all()
    result = lab.dag("accept")
    check("accept 交出外部动作清单，dry-run 下不执行", result.get("external_actions") == ["external-action: 给新人发欢迎邮件"]
          and "不执行" in result["external_hint"] and os.path.isfile(f"{lab.root}/docs/mail.md"), result)

    lab = Lab("content", "scheduling: parallel-force")
    lab.task("01-a", "writer")
    lab.task("02-b", "writer", ["01-a"])
    check("parallel-force 忽略依赖", ids(lab.dag("next")) == ["01-a", "02-b"])
    lab = Lab("nonsense")
    check("kind 无效 → 报错", "kind" in lab.dag("next")["error"])


# ── 复查补漏 ───────────────────────────────────────────────


def test_force_lists_all_reasons():
    """--force 会一并越过所有拒绝理由，所以拒绝时必须一次说全。"""
    lab = Lab("content", files=["content/x.md"])
    lab.task("01-a", "writer")
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.write("content/x.md", "团队\n")
    agent.report("content/x.md")
    merger = lab.launch(lab.dag("next")["calls"][0])
    merger.write(".agent-team/candidate.md", "有问题\n")
    merger.report(".agent-team/candidate.md", quality="failed", notes=["缺章节"])
    lab.dag("next")
    write(f"{lab.root}/content/x.md", "用户中途改的\n")
    error = lab.dag("accept").get("error", "")
    check("质量不通过、会覆盖用户改动，两条都说明", "failed" in error and "content/x.md" in error, error)
    result = lab.dag("accept", "--force")
    check("用户确认后覆盖并备份", read(f"{lab.root}/content/x.md") == "团队\n"
          and read(f"{result.get('backup')}/content/x.md") == "用户中途改的\n", result)


def test_unchanged_outputs():
    """把没动过的文件报成产出，等于声称做了没做的事。"""
    for kind, owner, rel in (("development", "dev", "src/old.txt"), ("content", "writer", "content/old.txt"),
                             ("office", "hr", "docs/old.txt")):
        lab = Lab(kind, files=[rel])
        lab.task("01-a", owner)
        agent = lab.launch(lab.dag("next")["calls"][0])
        reason = agent.report(rel)
        check(f"{kind}: 没改却声明 → 退回", reason and rel in reason and "没有改动" in reason, reason)
        agent.report(rel, again=True)
        result = lab.dag("next")
        check(f"{kind}: 坚持声明 → 记一次失败并重试", ids(result) == ["01-a"] and lab.get("01-a").attempts == 2, result)
        agent = lab.launch(result["calls"][0]) if ids(result) == ["01-a"] else agent
        agent.write(rel, "改过\n")
        check(f"{kind}: 真改了 → 通过", agent.report(rel) is None)
    lab = Lab(files=["src/old.txt"])
    lab.task("01-a")
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.write("src/new.txt")
    check("声明整个目录 → 只收改过的文件", agent.report("src") is None and lab.get("01-a").files == ["src/new.txt"],
          lab.get("01-a").files)


def test_merger_candidate():
    lab = Lab(files=["package-lock.json"])
    lab.task("01-a")
    merger = lab.launch(lab.work(lab.dag("next"))["calls"][0])
    reason = merger.report()
    check("没写候选 → 退回", reason and "candidate.md" in reason, reason)
    merger.write(".agent-team/candidate.md", "通过\n")
    write(f"{lab.root}/package-lock.json", "npm install 改的\n")
    reason = merger.report()
    check("校验弄脏了主工作区 → 要求还原", reason and "package-lock.json" in reason, reason)
    git(lab.root, "checkout", "-q", "--", "package-lock.json")
    check("还原后通过", merger.report(again=True) is None)
    check("候选就绪，产出固定是候选", lab.dag("next")["action"] == "present"
          and lab.get("zz-merge").files == [".agent-team/candidate.md"], lab.get("zz-merge").files)
    lab.task("02-b", deps=["01-a"])
    merger = lab.launch(lab.work(lab.dag("next"))["calls"][0])
    check("任务变化后重新收尾，旧候选不能冒充新的", "candidate.md" in (merger.report(".agent-team/candidate.md") or ""))


def test_late_report_of_old_attempt():
    """retry 时旧 agent 还活着：它之后的回报不能算到新的一次头上。"""
    for kind, owner, rel in (("development", "dev", "src/a.txt"), ("content", "writer", "content/a.txt")):
        lab = Lab(kind)
        lab.task("01-a", owner)
        old = lab.launch(lab.dag("next")["calls"][0])
        new = lab.launch(lab.dag("retry", "01-a")["calls"][0])
        check(f"{kind}: 两次尝试的工作区互不相干", old.space != new.space and os.path.isdir(old.space), old.space)
        old.write(rel, "旧\n")
        check(f"{kind}: 旧 agent 的回报被忽略", old.report(rel) is None and lab.get("01-a").quality == "pending")
        new.write(rel, "新\n")
        new.report(rel)
        lab.finish_all()
        lab.dag("accept")
        check(f"{kind}: 采用新的一次", read(f"{lab.root}/{rel}") == "新\n", read(f"{lab.root}/{rel}"))


def test_session_in_linked_worktree():
    """用户在另一个 worktree 里开会话，不能串到主仓库正在进行的一轮。"""
    lab = Lab()
    lab.task("01-main")
    lab.dag("next")
    tree = f"{lab.repo}-side"
    git(lab.repo, "worktree", "add", "-q", "-b", "side", tree, "main")
    done = subprocess.run([sys.executable, f"{PLUGIN}/scripts/dag.py", "next"], cwd=tree, capture_output=True, text=True)
    check("空的 worktree 会话 → 从拆任务开始", json.loads(done.stdout).get("action") == "plan", done.stdout)
    os.environ["CLAUDE_PROJECT_DIR"] = tree  # 真实运行时给 hook 的就是会话目录
    side = Lab(repo=tree)
    side.task("01-side")
    result = side.finish_all()
    check("在 worktree 会话里照常跑完并合并到它的分支", result.get("action") == "present"
          and side.dag("accept").get("merged_into") == "side" and os.path.isfile(f"{tree}/src/01-side.txt"), result)
    check("主仓库那一轮没有被动过", lab.get("01-main").status == "in_progress")


def test_unicode_names():
    lab = Lab(files=["src/说明 一.txt"])
    lab.task("01-a")
    lab.task("02-b")
    a, b = [lab.launch(c) for c in lab.dag("next")["calls"]]
    a.write("src/说明 一.txt", "甲\n")
    b.write("src/说明 一.txt", "乙\n")
    a.report("src/说明 一.txt")
    b.report("src/说明 一.txt")
    result = lab.dag("next")
    check("冲突提示里的中文文件名可读", "src/说明 一.txt" in result["calls"][0]["prompt"], result["calls"][0]["prompt"])
    retry = lab.launch(result["calls"][0])
    names = ["src/app/[id]/page.tsx", "src/:x.txt", "src/a*b.txt"]  # 在 git 路径参数里都有特殊含义
    for name in names:
        retry.write(name)
    write(f"{retry.cwd}/src/app/i/page.tsx")
    retry.report(*names, again=True)
    result = lab.dag("next")
    check("带通配符的文件名按字面处理", all(os.path.isfile(f"{lab.root}/{n}") for n in names)
          and not os.path.exists(f"{lab.root}/src/app/i/page.tsx"), result)


def test_commit_message_hook():
    """仓库用 commitlint 之类的 commit-msg hook：约定式提交和 `Merge … into …` 放行，其余拒绝。"""
    lab = Lab()
    hook = f"{lab.root}/.git/hooks/commit-msg"
    write(hook, "#!/bin/sh\nhead -1 \"$1\" | grep -qE '^(feat|fix|docs): |^Merge .+ into ' || { echo 不合规; exit 1; }\n")
    os.chmod(hook, 0o755)
    lab.task("01-a")
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.write("src/a.txt")
    git(agent.cwd, "add", "-A")
    git(agent.cwd, "commit", "-qm", "feat: a")
    agent.report("src/a.txt")
    result = lab.finish_all()
    check("合并提交能通过", result.get("action") == "present" and lab.dag("accept").get("merged_into") == "main", result)


def test_reject_keeps_a_way_back():
    lab = Lab()
    lab.task("01-a")
    agent = lab.launch(lab.dag("next")["calls"][0])
    check("agent 可能还在运行 → 先确认", "01-a" in lab.dag("reject").get("error", ""))
    agent.write("src/a.txt")
    agent.report("src/a.txt")
    lab.finish_all()
    tip = git(lab.root, "rev-parse", "HEAD")
    lab.dag("reject")
    check("丢弃的分支可以按提交号找回", tip in read(f"{lab.root}/.agent-team/log.md")
          and git(lab.root, "cat-file", "-t", tip) == "commit")

    lab = Lab("content")
    lab.task("01-a", "writer")
    lab.task("02-b", "writer")
    first, _ = [lab.launch(c) for c in lab.dag("next")["calls"]]
    first.write("content/a.md", "写好了\n")
    first.report("content/a.md")
    lab.dag("next")
    check("中途放弃需要 --force", "02-b" in lab.dag("reject").get("error", ""))
    result = lab.dag("reject", "--force")
    check("放弃的产出归档，不直接删除", read(f"{result.get('history')}/discarded/content/a.md") == "写好了\n", result)


def test_file_parallel():
    """office 并发的前提（docs/02）：strict，且写入范围不重叠。"""
    def started(config, *owners):
        lab = Lab("office", f"none_concurrency: file-parallel\n{config}")
        for i, owner in enumerate(owners):
            lab.task(f"{i:02}-t", owner)
        return len(ids(lab.dag("next")))
    strict = "files_scope_enforcement: strict"
    check("写入范围互不重叠 → 并发", started(strict, "hr", "qa", "dev") == 3)
    check("范围相同的排队，其余并发", started(strict, "hr", "hr", "qa") == 2)
    check("advisory 保证不了不重叠 → 依次", started("", "hr", "qa") == 1)


def test_next_steps_surface():
    lab = Lab()
    lab.task("01-a")
    agent = lab.launch(lab.dag("next")["calls"][0])
    agent.write("src/a.txt")
    agent.report("src/a.txt", next_steps=["补一份文档"])
    result = lab.dag("next")
    check("agent 的后续建议交给主会话", result["finished"][0].get("next_steps") == ["补一份文档"], result)


def test_state_dir_ignored():
    """.agent-team/ 里有快照和项目副本，默认不该被 git add -A 带走。"""
    for tracked in (False, True):
        lab = Lab()
        write(f"{lab.root}/.gitignore", ".claude/worktrees/\n")
        if tracked:
            write(f"{lab.root}/.agent-team/evidence/worktrees.jsonl", "{}\n")
        git(lab.root, "add", "-A")
        git(lab.root, "commit", "-qm", "ignore")
        lab.task("01-a")
        lab.dag("next")
        status = git(lab.root, "status", "--porcelain")
        if tracked:
            check("项目有意提交 .agent-team → 不干预", "tasks/" in status and not
                  os.path.exists(f"{lab.root}/.agent-team/.gitignore"), status)
        else:
            check("默认被忽略", status == "", status)
    lab = Lab("office", files=["docs/a.md"])
    subprocess.run([sys.executable, f"{PLUGIN}/hooks/office-snapshot-guard.py"], text=True, check=True,
                   input=json.dumps({"cwd": lab.root, "session_id": "s", "tool_input": {"file_path": "docs/a.md"}}))
    check("快照先于内核创建目录时也一样", read(f"{lab.root}/.agent-team/.gitignore") == "*\n"
          and read(f"{lab.root}/.agent-team/snapshots/s/docs/a.md") == "原文\n")


def test_team_config_is_protected():
    """改 README 是常见任务；弄丢或改动 team-config 会让整个项目认不出来，或者放松限制。"""
    config = "files_scope_enforcement: strict\napply_policy: require-review"
    for kind, owner in (("development", "doc"), ("content", "doc")):
        lab = Lab(kind, config, agents={"doc": "README.md"})
        lab.task("01-a", owner)
        agent = lab.launch(lab.dag("next")["calls"][0])
        original = read(f"{agent.space}/README.md")
        for label, text in {"重写时弄丢": "# 新 README\n",
                            "关掉 strict": original.replace("strict", "advisory"),
                            "改成自动生效": original.replace("require-review", "auto-apply")}.items():
            agent.write("README.md", text)
            reason = agent.report("README.md") or ""
            check(f"{kind}: {label} → 退回", "team-config" in reason, reason)
        agent.write("README.md", original + "\n## 用法\n\n新增一节\n")
        check(f"{kind}: 只改其他内容 → 通过", agent.report("README.md") is None)


def test_config_values():
    """设置写错不能静默变成缺省值，否则想要 strict / dry-run 的人得到的是更宽松的行为。"""
    for config, word in (("apply_policy: dryrun", "apply_policy"), ("files_scope_enforcement: Strict", "files_scope_enforcement"),
                         ("files_scope_enforcement: strict（见下）", "files_scope_enforcement"), ("scheduling: serial", "scheduling"),
                         ("isolation: worktree", "isolation"), ("none_concurrency: 2", "none_concurrency")):
        lab = Lab(config=config)
        lab.task("01-a")
        error = lab.dag("next").get("error", "")
        check(f"{config} → 拒绝并指出可用的值", word in error and "/" in error, error)
    lab = Lab("marketing")
    check("未知 kind → 拒绝", "marketing" in lab.dag("next").get("error", ""))

    def project(text):
        root = tempfile.mkdtemp(dir=TMP)
        write(f"{root}/README.md", text)
        return dag.Project(root)
    p = project("# demo\n\n## team-config\n```yaml\nkind: 'office'   # 办公\n```\n\n## 示例\n\n```yaml\nisolation: git-worktree\n"
                "apply_policy: auto-apply\nfiles_scope_enforcement: strict\n```\n")
    check("配置只取 team-config 代码块，不受后文示例影响", (p.isolation, p.strict) == ("none", False), (p.isolation, p.strict))
    check("office 缺省 dry-run", p.apply_policy == "dry-run", p.apply_policy)
    p = project("# demo\n\n用 agent-team 编排，设置见下面的 team-config。\n\n```bash\nnpm i\n```\n\n## team-config\n\n```yaml\nscheduling: dag\n"
                "kind: content\nfiles_scope_enforcement: strict\n```\n")
    check("前文提到 team-config、中间隔着别的代码块也能找到", (p.isolation, p.strict, p.apply_policy) == ("directory-fork", True, "require-review"))
    p = project("# demo\n\n## team-config\n\nkind: development\nfiles_scope_enforcement: strict\n")
    check("没写成代码块仍然生效", p.isolation == "git-worktree" and p.strict)


def test_file_clock():
    """文件时间的精度可能只有几毫秒（ext4），时钟也可能与系统不一致（WSL、网络盘）；先后判断不能因此出错。"""
    class Shifted:
        """时钟慢 5 分钟、精度 50 毫秒的文件系统。"""
        def __getattr__(self, name):
            real = getattr(os, name)
            if name not in ("stat", "lstat", "fstat"):
                return real

            def stat(target):
                st = real(target)
                return types.SimpleNamespace(**{k: int((getattr(st, k) - 300) * 20) / 20 for k in ("st_mtime", "st_ctime")})
            return stat
    dag.os = Shifted()
    try:
        lab = Lab("content", files=["content/old.md", "content/same.md"])
        lab.task("01-a", "writer")
        lab.task("02-b", "writer")
        first, second = (lab.launch(call) for call in lab.dag("next")["calls"])
        first.write("content/old.md", "新\n")
        reason = first.report("content/old.md")
        check("刚写的文件算有改动，没动过的不算", reason is None, reason)
        check("没动过的文件仍会被识破", "没有改动" in (second.report("content/same.md") or ""))
        second.write("content/new.md")
        second.report("content/new.md", again=True)
        merger = lab.launch(lab.dag("next")["calls"][0])
        merger.write(".agent-team/candidate.md")
        merger.report(".agent-team/candidate.md")
        lab.dag("next")
        result = lab.dag("accept")
        check("用户没改过的文件不会被当成改过", result.get("applied") == ["content/new.md", "content/old.md"], result)
    finally:
        dag.os = os


def test_state_is_kept_by_kernel():
    """旧写法的 agent 会自己把 status: done 写回任务文件，office 没有隔离，内核会以为状态被篡改而停下。"""
    for kind, owner in (("office", "hr"), ("content", "writer")):
        lab = Lab(kind)
        lab.task("01-a", owner)
        agent = lab.launch(lab.dag("next")["calls"][0])

        def denied(target, **who):
            payload = {"tool_input": {"file_path": target}, "cwd": lab.root, **who}
            out = subprocess.run([sys.executable, SCOPE_GUARD], input=json.dumps(payload), capture_output=True, text=True).stdout
            return json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"] if out else None
        mine = {"agent_type": owner, "agent_id": agent.id}
        reason = denied(lab.get("01-a").path, **mine) or ""
        check(f"{kind}: agent 改任务文件 → 拦下并说明结果该写在哪", "结果块" in reason, reason)
        check(f"{kind}: 本轮状态和快照也不能改",
              all(denied(f"{lab.root}/.agent-team/{f}", **mine) for f in ("run.json", "snapshots/x/a.md")))
        check(f"{kind}: 自己的产出照写", denied(f"{agent.space}/docs/a.md", **mine) is None)
        check(f"{kind}: 主会话和没有任务的 agent 不受影响", denied(lab.get("01-a").path) is None
              and denied(lab.get("01-a").path, agent_type="agent-team:requirement-gatherer", agent_id="x") is None)


def test_check():
    """开工前体检：把会在中途才暴露的配置问题提前、一次说清。"""
    lab = Lab(config="files_scope_enforcement: strict\nderivation_rules:\n  - pattern: x\n    roles: [dev, qa, \"other:helper\"]\n"
                     "  - pattern: y\n    roles:\n      - writer\n  - fallback: coordinator")
    shutil.rmtree(f"{lab.root}/.agent-team", ignore_errors=True)
    result = lab.dag("check")
    check("正常项目没有问题，列出设置和各 agent 的写入范围", result.get("problems") == [] and result["isolation"] == "git-worktree"
          and result["agents"]["dev"] == ["src/**"], result)
    check("只读，不留下文件", not os.path.exists(f"{lab.root}/.agent-team"))
    check("check 免授权", lifecycle.approve_step({"tool_input": {"command": f'python3 "{lifecycle.SCRIPT}" check'}, "cwd": lab.root}))

    agents = f"{lab.root}/.claude/agents"
    write(f"{agents}/noname.md", "---\ndescription: x\n---\n")
    write(f"{agents}/nodesc.md", "---\nname: nodesc\ndescription:\ntools: [Read]\n---\n")
    write(f"{agents}/folded.md", "---\nname: folded\ndescription:\n  写在下一行\n---\n")
    write(f"{agents}/nofront.md", "你是谁\n")
    os.remove(f"{agents}/qa.md")
    write(f"{lab.root}/README.md", read(f"{lab.root}/README.md") + "\n改动\n")
    problems = "\n".join(lab.dag("check").get("problems", []))
    check("指出 Claude Code 不会加载的定义", all(n in problems for n in ("noname.md", "nodesc.md", "nofront.md"))
          and "folded.md" not in problems, problems)
    check("指出派生规则里不存在的角色", "qa" in problems and "writer" not in problems, problems)
    check("指出未提交的改动", "README.md" in problems, problems)
    lab.task("01-a", "nodesc")
    git(lab.root, "checkout", "-q", "README.md")
    result = lab.dag("next")
    check("next 也不认不会被加载的 owner", result["action"] == "fix" and "nodesc" in result["problems"][0], result)

    lab = Lab("content")
    shutil.rmtree(f"{lab.root}/.claude")
    result = lab.dag("check")
    check("没有 agent → 指出并给出办法", any("init" in p for p in result["problems"]), result)
    write(f"{lab.root}/README.md", "# 还没配置\n")
    check("还没配置 → 指向 init", "init" in lab.dag("check").get("error", ""))
    lab = Lab("development", repo=tempfile.mkdtemp(dir=TMP))
    shutil.rmtree(f"{lab.root}/.git")
    check("development 不在 git 仓库里 → 指出", any("git" in p for p in lab.dag("check")["problems"]))
    lab = Lab(config="apply_policy: nope")
    check("设置无效 → 报错", "apply_policy" in lab.dag("check").get("error", ""))


def test_documented_examples():
    """README 里的配置和 agent 示例照抄能用；仓库里的示例项目没有过时。"""
    def problems(folder):
        git(folder, "init", "-q")
        git(folder, "add", "-A")
        git(folder, "commit", "-qm", "x")
        lab.root = folder
        result = lab.dag("check")
        return result.get("problems", result)
    lab = Lab("content")
    readme = read(f"{PLUGIN}/README.md")
    config = re.search(r"(?s)````markdown\n(.*?)````", readme).group(1)
    agent = re.search(r"(?s)```markdown\n(---\n.*?)```", readme).group(1)
    d = tempfile.mkdtemp(dir=TMP)
    write(f"{d}/README.md", "# x\n\n" + config)
    for role in ("developer", "tester"):
        write(f"{d}/.claude/agents/{role}.md", agent.replace("name: developer", f"name: {role}"))
    check("README 的示例", problems(d) == [], problems(d))

    home = os.path.dirname(PLUGIN)
    samples = [os.path.dirname(os.path.dirname(p)) for p in glob.glob(f"{home}/demo/*/.claude/agents") + glob.glob(f"{home}/pressure-test/*/.claude/agents")]
    check("找到示例项目", len(samples) == 5, samples)
    for sample in samples:
        d = tempfile.mkdtemp(dir=TMP)
        shutil.copytree(f"{sample}/.claude", f"{d}/.claude")
        shutil.copy(f"{sample}/README.md", d)
        check(f"示例项目 {os.path.basename(sample)}", problems(d) == [], problems(d))


def test_dry_run():
    """apply_policy: dry-run —— accept 只结束本轮并保留成果，不合并、不覆盖。"""
    lab = Lab(config="apply_policy: dry-run")
    lab.task("01-a")
    lab.finish_all()
    result = lab.dag("accept")
    branch = result.get("branch", "main")
    check("development: main 不变，成果留在整合分支", "merged_into" not in result and git(lab.root, "branch", "--show-current") == "main"
          and not os.path.exists(f"{lab.root}/src/01-a.txt") and branch.startswith("agent-team/integration-")
          and git(lab.root, "show", f"{branch}:src/01-a.txt") == "01-a", result)
    check("development: 任务的 worktree 已清理", len(git(lab.root, "worktree", "list").splitlines()) == 1 and "kept" not in result, result)
    lab = Lab("content", "apply_policy: dry-run")
    lab.task("01-a", "writer")
    lab.finish_all()
    result = lab.dag("accept")
    check("content: 主工作区不变，成果留在归档里", "applied" not in result and not os.path.exists(f"{lab.root}/content")
          and read(f"{result.get('outputs')}/content/01-a.txt") == "01-a\n", result)


def test_reject_spares_unrelated_work():
    """同类型的 agent 也可能在做和本轮无关的事，reject 不能删掉它的分支。"""
    lab = Lab()
    lab.task("01-a")
    call = lab.dag("next")["calls"][0]
    mine = lab.launch(call)
    other = lab.launch({**call, "prompt": "顺手修个小问题"})
    other.write("src/other.txt")
    other.commit()
    mine.write("src/a.txt")
    mine.commit()
    mine.report("src/a.txt")
    result = lab.dag("reject")
    check("无关 agent 的 worktree 和分支保留并报告", os.path.isfile(f"{other.cwd}/src/other.txt")
          and result.get("kept") == [other.cwd] and not os.path.isdir(mine.cwd), result)


def test_small_things():
    lab = Lab()
    lab.task("01-a")
    write(f"{lab.root}/.agent-team/tasks/._01-a.md", "\0\0AppleDouble")
    check("忽略 macOS 在外置磁盘上留下的 ._ 文件", ids(lab.dag("next")) == ["01-a"])
    result = lab.dag("skip", "01-a")
    check("全部跳过 → 不派 Merger，没有候选，提示结束本轮", result["action"] == "present" and "candidate" not in result
          and "reject" in result["hint"] and not os.path.exists(lab.get("zz-merge").path), result)
    check("全部跳过 → 没有东西可 accept", "error" in lab.dag("accept", "--force"))
    started = lab.get("01-a").text("started_at")
    check("时间带时区，不受夏令时影响", started.endswith("+00:00"), started)


def test_hand_edited_status():
    lab = Lab()
    lab.task("01-a", extra="status: done\n")
    lab.task("02-b", deps=["01-a"])
    result = lab.dag("next")
    check("手工标成 done → 不认", result["action"] == "fix" and "01-a" in result["problems"][0], result)


if __name__ == "__main__":
    sys.exit(harness.main())
