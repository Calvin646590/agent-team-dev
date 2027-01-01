#!/usr/bin/env python3
"""调度内核自测（ADR-0056）：agent-team/scripts/dag.py + hooks/task-lifecycle.py。

在真实 git 仓库和真实文件上走完整流程。agent 由测试代码扮演，派发 / 启动 / 停止都经过真实 hook 代码。
用法：test_dag.py [测试名...]。退出码：全过 0；任一失败 1。"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile

import harness
from harness import PLUGIN, TMP, check, git, read, result_block, write

LIFECYCLE = os.path.join(PLUGIN, "hooks", "task-lifecycle.py")
SCOPE_GUARD = os.path.join(PLUGIN, "hooks", "files-scope-guard.py")
spec = importlib.util.spec_from_file_location("task_lifecycle", LIFECYCLE)
lifecycle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lifecycle)
dag = lifecycle.dag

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

    def say(self, message, again=False):
        """结束并给出最后一条消息；被退回时返回原因。"""
        out = self.lab.hook("SubagentStop", agent_type=self.type, agent_id=self.id, cwd=self.cwd,
                            last_assistant_message=message, stop_hook_active=again)
        return out["reason"] if out else None

    def report(self, *outputs, again=False, **extra):
        return self.say(result_block(self.task, outputs, **extra), again)


class Lab:
    AGENTS = {"dev": "src/**", "qa": "test/**", "writer": "content/**", "hr": "docs/**"}

    def __init__(self, kind="development", config="", files=(), sub="", repo=None):
        self.repo = repo or tempfile.mkdtemp(dir=TMP)
        self.root = os.path.join(self.repo, sub) if sub else self.repo
        write(f"{self.root}/README.md", f"# demo\n\n## team-config\n```yaml\nkind: {kind}\n{config}\n```\n")
        write(f"{self.root}/.gitignore", ".agent-team/\n.claude/worktrees/\nnode_modules/\n")
        for name, scope in self.AGENTS.items():
            write(f"{self.root}/.claude/agents/{name}.md",
                  f"---\nname: {name}\nfiles_scope:\n  write: [\"{scope}\"]\n---\n你是 {name}\n")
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
        def now(cls):
            return cls(2027, 1, 1, 12, 30, 45)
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

    lab = Lab()
    lab.task("01-a")
    lab.dag("next")
    result = lab.dag("skip", "01-a")
    check("全部跳过 → 没有 Merger，质量未知", result["action"] == "present" and result["quality"] == "unknown", result)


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
    """推进类命令免授权；accept / reject 和任何夹带都不放行。"""
    script = f"{PLUGIN}/scripts/dag.py"

    def approved(command, **extra):
        out = lifecycle.approve_step({"tool_name": "Bash", "tool_input": {"command": command}, **extra})
        return bool(out) and out["hookSpecificOutput"]["permissionDecision"] == "allow"
    for args in ("next", "retry 01-a 02-b", "skip 01-a", "assign 01-a dev", "fail 01-a '崩溃: $HOME 不展开'", 'fail 01-a "没有回报；超时"'):
        check(f"放行 {args}", approved(f'python3 "{script}" {args}'))
    check("路径不加引号也放行", approved(f"python3 {script} next"))
    for args in ("accept", "accept --force", "reject", "next; rm -rf x", "next && id", "next > /etc/x", "next\nid", "skip $(id)",
                 'fail 01-a "$(id)"', 'fail 01-a "`id`"', 'fail 01-a "a" "$(id)"', "fail 01-a 'a'$(id)", "skip 01-a|id"):
        check(f"不放行 {args!r}", not approved(f'python3 "{script}" {args}'))
    check("不放行别处的同名脚本", not approved('python3 "/tmp/scripts/dag.py" next') and not approved(f'cd /tmp && python3 "{script}" next'))
    check("plan 模式不放行", not approved(f'python3 "{script}" next', permission_mode="plan"))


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
    check("上一次的 fork 保留", any(".old-" in n for n in os.listdir(f"{lab.root}/.agent-team/forks")))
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

    def denied(target, agent_type="writer"):
        done = subprocess.run([sys.executable, SCOPE_GUARD], text=True, capture_output=True, input=json.dumps(
            {"agent_type": agent_type, "cwd": lab.root, "tool_input": {"file_path": target}}))
        assert done.returncode == 0, done.stderr
        return '"deny"' in done.stdout
    check("没有任务时不限制", not denied("content/a.md"))
    agent = lab.launch(lab.dag("next")["calls"][0])
    check("任务期间直接改主工作区 → 拒绝", denied("content/a.md") and denied(f"{lab.root}/README.md"))
    check("写自己的 fork → 放行", not denied(f"{agent.space}/content/a.md"))
    check("写别人的 fork → 拒绝", denied(f"{lab.root}/.agent-team/forks/writer-09-z/content/a.md"))
    check("其他 agent 不受影响", not denied("content/a.md", "hr"))
    agent.write("content/a.md")
    agent.report("content/a.md")
    merge = lab.dag("next")
    lab.launch(merge["calls"][0])
    check("Merger 可以写候选", not denied(f"{lab.root}/.agent-team/candidate.md", dag.MERGER))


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
    check("accept 交出外部动作清单", result.get("external_actions") == ["external-action: 给新人发欢迎邮件"]
          and result["apply_policy"] == "dry-run" and os.path.isfile(f"{lab.root}/docs/mail.md"), result)

    lab = Lab("office", "none_concurrency: file-parallel")
    lab.task("01-a", "hr")
    lab.task("02-b", "hr")
    check("file-parallel 允许并发", ids(lab.dag("next")) == ["01-a", "02-b"])
    lab = Lab("content", "scheduling: parallel-force")
    lab.task("01-a", "writer")
    lab.task("02-b", "writer", ["01-a"])
    check("parallel-force 忽略依赖", ids(lab.dag("next")) == ["01-a", "02-b"])
    lab = Lab("nonsense")
    check("kind 无效 → 报错", "kind" in lab.dag("next")["error"])


if __name__ == "__main__":
    sys.exit(harness.main())
