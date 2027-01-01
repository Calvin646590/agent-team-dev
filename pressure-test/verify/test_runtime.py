#!/usr/bin/env python3
"""第 3 层：在真实 Claude Code 运行时里跑插件（模型由本地假模型代替，见 runtime.py）。

单元测试喂给 hook 的 payload 是我们以为的样子；这里的 payload、时机和权限判断都来自运行时本身。
退出码：全过 0；任一失败 1；找不到 Claude Code 可执行文件 77（跳过，不算通过）。"""
import json
import os
import re
import shutil
import sys
import tempfile

import harness
from harness import PLUGIN, TMP, check, git, read, result_block, write
from runtime import ApiError, claude, find_claude, run_session, text_of, tool


def jsonl(path):
    return [json.loads(line) for line in (read(path) or "").splitlines() if line.strip()]


def project(kind, agents, enforcement="strict", policy=""):
    """agents: {name: write glob}。返回已提交的 git 项目。"""
    d = tempfile.mkdtemp(dir=TMP)
    write(f"{d}/README.md", f"# demo\n\n## team-config\n```yaml\nkind: {kind}\n"
                            f"files_scope_enforcement: {enforcement}\n" + (f"apply_policy: {policy}\n" if policy else "") + "```\n")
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


def test_install_as_documented():
    """照 README 的命令从 GitHub 安装（地址改写到本地仓库，不联网），再用装好的插件推进一步。"""
    home, source = tempfile.mkdtemp(dir=TMP), os.path.join(tempfile.mkdtemp(dir=TMP), "repo")
    shutil.copytree(PLUGIN, source, ignore=shutil.ignore_patterns(".git"))
    git(source, "init", "-q", "-b", "main")
    git(source, "add", "-A")
    git(source, "commit", "-qm", "x")
    url = "https://github.com/Calvin646590/agent-team"
    write(f"{home}/.gitconfig", f'[url "file://{source}"]\n\tinsteadOf = {url}\n\tinsteadOf = {url}.git\n')
    commands = re.findall(r"(?m)^/(plugin .+)$", read(f"{PLUGIN}/README.md"))
    check("README 写了安装命令", len(commands) == 2, commands)
    for command in commands:
        done = claude(home, *command.split())
        check(f"/{command} 成功", done.returncode == 0, done.stdout + done.stderr)
    done = claude(home, "plugin", "validate", "--strict", PLUGIN)
    check("插件与安装清单通过官方校验", done.returncode == 0, done.stdout + done.stderr)

    d = project("development", {"dev": "src/**"})
    task(d, "01-a", "dev")

    def from_skill(body):  # 命令取自 skill 正文，路径应指向安装位置
        text = "\n".join(text_of(m["content"]) for m in body["messages"])
        return tool("Bash", command=re.search(r'python3 "[^"]+/dag\.py" next', text).group(0), description="推进")
    run = run_session(d, {"main": [tool("Skill", skill="agent-team:scheduler"), from_skill]}, allow=("Skill",),
                      mode="default", home=home)
    if healthy(run):
        check("装好的插件能推进任务，且不用授权", "start 01-a" in (read(f"{d}/.agent-team/log.md") or "")
              and run.denials() == [], run.results)
        check("用的是安装位置里的内核", run.sent(f"{home}/.claude/plugins/"))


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


# ── 完整流程 ───────────────────────────────────────────────

DAG = f'python3 "{PLUGIN}/scripts/dag.py"'
CLICK_ACCEPT = f"Bash({DAG} accept)"  # 代表用户在授权提示里点了允许


def pilot(*then, **agent_options):
    """主会话剧本：照 scheduler skill 的约定运行 next 并照做，到 present 后依次执行 then 里的命令。

    agent 结束得快时，通知会附在工具结果后面一起送来，之后不再另开回合，所以同样要接着运行 next。"""
    then = list(then)

    def step(body):
        content = body["messages"][-1]["content"]
        results = [text_of([b]) for b in content if b.get("type") == "tool_result"] if isinstance(content, list) else []
        # 运行时会在输出后面附加提示，只解析开头的 JSON
        answer = json.JSONDecoder().raw_decode(results[0])[0] if results and results[0].startswith("{") else {}
        if answer.get("action") == "call_agent":
            return [tool("Agent", **call, **agent_options) for call in answer["calls"]]
        if answer.get("action") == "present" and then:
            return tool("Bash", command=f"{DAG} {then.pop(0)}", description="收尾")
        if (answer or any("Async agent launched" in r for r in results)) and "<task-notification>" not in text_of(content):
            return None  # 结束本轮，等完成通知
        return tool("Bash", command=f"{DAG} next", description="推进")
    return [step] * 60


def task(d, task_id, owner, deps=()):
    write(f"{d}/.agent-team/tasks/{task_id}.md",
          f"---\nid: {task_id}\ntitle: 任务 {task_id}\nowner: {owner}\ndepends_on: [{', '.join(deps)}]\n---\n\n说明-{task_id}\n")


def prompt_field(body, label):
    """从内核生成的提示词里取一行的值。"""
    text = text_of(body["messages"][0]["content"])
    return next(line.split("：", 1)[1] for line in text.splitlines() if line.startswith(label))


def test_development_flow():
    """后台 agent + 有远端的仓库：派发、回收、合并、收尾，用户授权后 accept。"""
    d = project("development", {"dev": "src/**", "qa": "test/**"})
    origin = tempfile.mkdtemp(dir=TMP)
    git(origin, "init", "-q", "--bare")
    git(d, "remote", "add", "origin", origin)
    git(d, "push", "-q", "-u", "origin", "main")
    task(d, "01-a", "dev")
    task(d, "02-b", "dev", ["01-a"])
    task(d, "03-c", "qa", ["01-a"])
    nagged = []

    def forgetful(body):  # 第一次忘了给结果块
        nagged.append(1)
        return "做完了" if len(nagged) == 1 else result_block("03-c", ["test/c.txt"])
    run = run_session(d, {
        "main": [tool("Skill", skill="agent-team:scheduler"), *pilot("accept")],
        "01-a": [lambda b: tool("Read", file_path=prompt_field(b, "任务说明")),
                 tool("Write", file_path="src/a.txt", content="上游内容\n")],
        "02-b": [tool("Bash", command="cat src/a.txt", description="看上游"),
                 tool("Write", file_path="src/b.txt", content="B\n")],
        "03-c": [tool("Write", file_path="test/c.txt", content="C\n")],
        "zz-merge": [lambda b: tool("Read", file_path=prompt_field(b, "任务说明")),
                     tool("Write", file_path=f"{d}/.agent-team/candidate.md", content="**结论**：passed\n")],
    }, {"01-a": result_block("01-a", ["src/a.txt"]), "02-b": result_block("02-b", ["src/b.txt"]), "03-c": forgetful,
        "zz-merge": result_block("zz-merge", [".agent-team/candidate.md"])}, allow=("Agent", "Skill", "Bash(cat *)"))
    if not healthy(run):
        return
    log = read(f"{d}/.agent-team/log.md") or ""
    check("推进全程不需要授权，模型自行 accept 被权限系统拦下", run.denials() == [f"{DAG} accept"], run.denials())
    check("accept 之前 main 不变", git(d, "ls-tree", "-r", "--name-only", "main", "src") == "")
    check("agent 能读到任务说明", run.sent("说明-01-a", to="01-a"))
    check("下游 worktree 里有上游成果", run.sent("上游内容", to="02-b"))
    check("忘了结果块 → 被退回并补上", run.sent("缺少结果块", to="03-c") and "report 03-c" in log, log)
    check("收尾 agent 读到各任务回报", run.sent("src/b.txt", to="zz-merge"))
    run = run_session(d, {"main": [tool("Bash", command=f"{DAG} accept", description="接受")]},
                      prompt="/agent-team:agent-team accept [[script:main]]", allow=(CLICK_ACCEPT,))
    check("用户授权后 accept 执行", run.code == 0 and run.denials() == [], run.denials())
    check("accept 后 main 有全部成果", git(d, "branch", "--show-current") == "main"
          and [read(f"{d}/{f}") for f in ("src/a.txt", "src/b.txt", "test/c.txt")] == ["上游内容\n", "B\n", "C\n"], log)
    check("worktree 与临时分支已清理", len(git(d, "worktree", "list").splitlines()) == 1
          and git(d, "branch", "--format=%(refname:short)") == "main", git(d, "branch"))
    check("隔离留痕保留", {r["file"] for r in jsonl(f"{d}/.agent-team/evidence/worktrees.jsonl")}
          == {"src/a.txt", "src/b.txt", "test/c.txt"})


def test_content_flow_from_command():
    """从斜杠命令进入、前台 agent、directory-fork；agent 直接改主工作区会被拦。"""
    d = project("content", {"writer": "content/**"})
    write(f"{d}/content/a.md", "旧稿\n")
    task(d, "01-draft", "writer")

    def in_fork(rel):
        return lambda b: tool("Write", file_path=f"{prompt_field(b, '工作区')}/{rel}", content="新稿\n")
    run = run_session(d, {
        "main": pilot("accept", run_in_background=False),
        "01-draft": [tool("Read", file_path=f"{d}/content/a.md"), tool("Write", file_path=f"{d}/content/a.md", content="越权\n"),
                     lambda b: tool("Read", file_path=f"{prompt_field(b, '工作区')}/content/a.md"), in_fork("content/a.md")],
        "zz-merge": [tool("Write", file_path=f"{d}/.agent-team/candidate.md", content="**结论**：passed\n")],
    }, {"01-draft": result_block("01-draft", ["content/a.md"]), "zz-merge": result_block("zz-merge", [".agent-team/candidate.md"])},
        prompt="/agent-team:agent-team resume [[script:main]]", allow=(CLICK_ACCEPT,))
    if not healthy(run):
        return
    log = read(f"{d}/.agent-team/log.md") or ""
    check("除了越权写入，没有别的权限被拒", run.denials() in ([], [f"{d}/content/a.md"]), run.denials())
    check("直接改主工作区被拦并指明去处", run.failed("请改写那里的副本"))
    check("accept 覆盖主工作区并备份", read(f"{d}/content/a.md") == "新稿\n" and "accept →" in log
          and any(read(os.path.join(b, "a.md")) == "旧稿\n" for b, _, files in os.walk(f"{d}/.agent-team/history")
                  if "a.md" in files), log)


def test_init():
    """在还没配置的目录里 init：说明读得到，检查不用授权，写好后检查通过。"""
    d = tempfile.mkdtemp(dir=TMP)

    def read_guide(body):  # 路径取自命令正文，应指向插件自己的 README
        text = "\n".join(text_of(m["content"]) for m in body["messages"])
        return tool("Read", file_path=re.search(r"`([^`\s]+/README\.md)`", text).group(1))

    def after_user_agrees(body):  # 写 .claude/ 必须由用户点允许，这里代表已经点过、文件已写好
        write(f"{d}/README.md", "# x\n\n## team-config\n\n```yaml\nkind: content\n```\n")
        write(f"{d}/.claude/agents/writer.md", "---\nname: writer\ndescription: 写手\nfiles_scope:\n  write: [\"docs/**\"]\n---\n你是写手\n")
        return tool("Bash", command=f"{DAG} check", description="检查")
    run = run_session(d, {"main": [read_guide, tool("Bash", command=f"{DAG} check", description="检查"), after_user_agrees]},
                      prompt="/agent-team:agent-team init content [[script:main]]", allow=(), mode="default")
    if healthy(run):
        check("读说明、运行 check 都不用授权", run.denials() == [], run.denials())
        check("读到了配置格式", "## team-config" in run.results[0][1], run.results[0])
        check("没配置时指向 init，写好后没有问题", "init" in run.results[1][1] and '"problems": []' in run.results[2][1], run.results)


def test_old_style_agent():
    """office 全流程。旧写法的 agent 会自己把 status: done 写回任务文件：被拦下并说明，任务照样完成。"""
    d = project("office", {"hr": "docs/**"}, enforcement="advisory")
    task(d, "01-a", "hr")
    path = f"{d}/.agent-team/tasks/01-a.md"
    run = run_session(d, {
        "main": pilot("accept", run_in_background=False),
        "01-a": [tool("Write", file_path=f"{d}/docs/a.md", content="A\n"), tool("Read", file_path=path),
                 tool("Edit", file_path=path, old_string="status: in_progress", new_string="status: done")],
        "zz-merge": [tool("Write", file_path=f"{d}/.agent-team/candidate.md", content="**结论**：passed\n")],
    }, {"01-a": result_block("01-a", ["docs/a.md"]), "zz-merge": result_block("zz-merge", [".agent-team/candidate.md"])},
        allow=("Agent", CLICK_ACCEPT))
    if healthy(run):
        check("改任务文件被拦，并说明结果写在哪", run.failed("由系统维护"), run.results)
        check("任务照样完成，accept 结束本轮", "accept →" in (read(f"{d}/.agent-team/log.md") or "")
              and read(f"{d}/docs/a.md") == "A\n", run.results)


def test_agent_definitions():
    """内核认为能派的 agent 必须正好是运行时真正加载的那些，否则派发时才报 Agent type not found。"""
    d = project("content", {"full": "docs/**"})
    head = "---\nname: {}\ndescription: {}\n---\nx\n".format
    samples = {"renamed-file": head("renamed", "x"), "sub/nested": head("nested", "x"), "colon": head("colon", "说明: 有冒号"),
               "folded": head("folded", "\n  写在下一行"), "quoted": head('"quoted"', "'x'"), "crlf": head("crlf", "x").replace("\n", "\r\n"),
               "bom": "\ufeff" + head("bom", "x"), "block": head("block", "|\n  多行\n  说明"), "hash": head("hash", '"#1 专家"'),
               "inner": head("inner", "'\"甲\" 专家'"), "crlf-folded": head("crlf-folded", "\n  x").replace("\n", "\r\n"),
               "blank": head("blank", ""), "empty": head("empty", '""'), "todo": head("todo", "# 待补"),
               "noname": "---\ndescription: x\n---\nx\n", "nodesc": "---\nname: nodesc\n---\nx\n", "nofront": "你是谁\n"}
    for name, text in samples.items():
        write(f"{d}/.claude/agents/{name}.md", text)
    run = run_session(d, {"main": [tool("Bash", command=f"{DAG} check", description="检查")]}, allow=(), mode="default")
    if healthy(run):
        names = {"full", "renamed", "nested", *samples}
        loaded = names & set(run.init()["agents"])
        known = names & set(json.JSONDecoder().raw_decode(run.results[0][1])[0]["agents"]) if run.results[0][1][:1] == "{" else None
        check("check 不用授权", run.denials() == [], run.results)
        check("内核与运行时认得的 agent 一致", known == loaded, f"只有内核认: {(known or set()) - loaded}；只有运行时认: {loaded - (known or set())}")


def test_agent_created_in_session():
    """会话中途新建的 agent 派不出去（README 和 skill 都这么说）；失败会被记下，新开会话就能接着做。"""
    d = project("content", {})
    task(d, "01-a", "late")

    def create_then_next(body):
        write(f"{d}/.claude/agents/late.md", "---\nname: late\ndescription: 新来的\n---\n你是新来的\n")
        return tool("Bash", command=f"{DAG} next", description="推进")
    step = pilot(run_in_background=False)
    run = run_session(d, {"main": [create_then_next, step[0]], "01-a": []})
    if healthy(run):
        log = read(f"{d}/.agent-team/log.md") or ""
        check("运行时不认识它，内核记下原因", run.failed("Agent type 'late' not found") and "fail 01-a" in log and "not found" in log, log)
    run = run_session(d, {
        "main": step,
        "01-a": [lambda b: tool("Write", file_path=f"{prompt_field(b, '工作区')}/a.md", content="A\n")],
        "zz-merge": [tool("Write", file_path=f"{d}/.agent-team/candidate.md", content="**结论**：passed\n")],
    }, {"01-a": result_block("01-a", ["a.md"]), "zz-merge": result_block("zz-merge", [".agent-team/candidate.md"])})
    log = read(f"{d}/.agent-team/log.md") or ""
    if healthy(run):
        check("新会话接着做完", "done 01-a" in log, log)


def test_crashed_agent():
    """agent 中途 API 出错：主会话只管运行 next，失败已经由 hook 记下，直接重派。

    顺带验证 auto-apply：校验通过后 accept 不用授权就生效。"""
    for label, background in (("后台", True), ("后台，派发返回之前就出错", True), ("前台", False)):
        d = project("content", {"writer": "content/**"}, policy="auto-apply")
        if "之前" in label:
            write(f"{d}/.claude/settings.json", json.dumps({"hooks": {"PostToolUse": [
                {"matcher": "Agent", "hooks": [{"type": "command", "command": "sleep 1"}]}]}}))
        task(d, "01-a", "writer")

        def flaky(body):  # 运行时会重试几次请求，所以第一次尝试里一直出错；重派的提示词里带着上次的原因
            if "模拟的 API 错误" not in text_of(body["messages"][0]["content"]):
                raise ApiError("模拟的 API 错误")
            return tool("Write", file_path=f"{prompt_field(body, '工作区')}/content/a.md", content="A\n")
        run = run_session(d, {
            "main": pilot("accept", run_in_background=background), "01-a": [flaky],
            "zz-merge": [tool("Write", file_path=f"{d}/.agent-team/candidate.md", content="**结论**：passed\n")],
        }, {"01-a": result_block("01-a", ["content/a.md"]), "zz-merge": result_block("zz-merge", [".agent-team/candidate.md"])},
            allow=("Agent",))
        log = read(f"{d}/.agent-team/log.md") or ""
        if healthy(run):
            check(f"{label}：记下原因，重派后完成", "fail 01-a attempt=1" in log and "模拟的 API 错误" in log
                  and "done zz-merge" in log, log)
            check("auto-apply：accept 免授权并生效", run.denials() == [] and read(f"{d}/content/a.md") == "A\n", run.denials())


def test_silent_agent():
    """一直不给结果块的 agent 会被重派；停下来等自己的后台命令的 agent 不会被误判，唤醒后照常回报。"""
    for waiting in (False, True):
        d = project("content", {"writer": "content/**"})
        task(d, "01-a", "writer")

        def last_words(body):
            text = "\n".join(text_of(m["content"]) for m in body["messages"])
            ready = os.path.exists(f"{d}/finished") if waiting else "没有给出有效的结果块" in text_of(body["messages"][0]["content"])
            return result_block("01-a", ["content/a.md"]) if ready else "先这样"
        steps = [lambda b: tool("Write", file_path=f"{prompt_field(b, '工作区')}/content/a.md", content="A\n")]
        if waiting:
            steps.append(tool("Bash", command=f"sleep 2; touch {d}/finished", description="长测试", run_in_background=True))
        run = run_session(d, {
            "main": pilot(), "01-a": steps, "zz-merge": [tool("Write", file_path=f"{d}/.agent-team/candidate.md", content="**结论**：passed\n")],
        }, {"01-a": last_words, "zz-merge": result_block("zz-merge", [".agent-team/candidate.md"])})
        log = read(f"{d}/.agent-team/log.md") or ""
        if healthy(run):
            check("等后台命令的 agent 没有被重派" if waiting else "没给结果块 → 自动重派", ("fail 01-a" in log) != waiting and "done zz-merge" in log, log)


def test_helper_agent():
    """执行任务的 agent 不能借自己派的 agent 绕过隔离。"""
    d = project("content", {"writer": "content/**"})
    write(f"{d}/.claude/agents/writer.md", "---\nname: writer\ndescription: 没有限制 tools\n---\n你是 writer\n")
    task(d, "01-a", "writer")
    helper = {"description": "帮手", "run_in_background": False}
    run = run_session(d, {
        "main": [tool("Bash", command=f"{DAG} next", description="推进"), pilot(run_in_background=False)[0]],
        "01-a": [tool("Agent", subagent_type="general-purpose", prompt="[[script:helper]] 写", **helper),
                 tool("Agent", subagent_type="Explore", prompt="[[script:look]] 查", **helper)],
        "helper": [tool("Write", file_path=f"{d}/content/direct.md", content="绕过\n")], "look": []})
    if healthy(run):
        check("会写文件的被拦，主工作区没有被改", run.failed("不要再派会写文件的 agent") and not os.path.exists(f"{d}/content/direct.md"), run.results)
        check("只读的 Explore 可以用", run.sent("[[script:look]]", to="look"))


def test_command_permissions():
    """斜杠命令只预授权自己的状态目录，其余照用户的权限设置来（这里是 default 模式，未授权即拒绝）。"""
    d = project("development", {"dev": "src/**"})
    run = run_session(d, {"main": [
        tool("Write", file_path=f"{d}/.agent-team/tasks/01-a.md",
             content="---\nid: 01-a\ntitle: 甲\nowner: dev\ndepends_on: []\n---\n\n说明\n"),
        tool("Bash", command=f"{DAG} next", description="推进"),
        tool("Bash", command=f"{DAG} skip 01-a", description="跳过"),
        tool("Bash", command="touch hacked", description="别的命令"),
        tool("Write", file_path=f"{d}/src/x.txt", content="1")]},
        prompt="/agent-team:agent-team start [[script:main]]", allow=(), mode="default")
    if healthy(run):
        check("写任务文件、运行 next 不用授权", "start 01-a" in (read(f"{d}/.agent-team/log.md") or ""), run.results)
        check("跳过任务、其他命令、项目文件都要授权",
              run.denials() == [f"{DAG} skip 01-a", "touch hacked", f"{d}/src/x.txt"], run.denials())


def test_agent_cannot_drive():
    """子 agent 不能运行调度命令，即使用户放行了全部 Bash。"""
    d = project("development", {"dev": "src/**"})
    task(d, "01-a", "dev")
    run = run_session(d, {"main": [tool("Agent", description="x", subagent_type="dev", prompt="[[script:sub]] 随便做点什么")],
                          "sub": [tool("Bash", command=f"cd . && {DAG} skip 01-a", description="x")]})
    if healthy(run):
        check("子 agent 推进调度被拦", run.failed("调度由主会话推进") and not os.path.exists(f"{d}/.agent-team/log.md"), run.results)


def test_dispatch_guard():
    """主会话没运行 next 就自行派发 → 被真实运行时拦下。"""
    d = project("development", {"dev": "src/**"})
    task(d, "01-a", "dev")
    run = run_session(d, {"main": [tool("Agent", description="x", subagent_type="dev", isolation="worktree",
                                        prompt=f"[[script:sub]] 做 {d}/.agent-team/tasks/01-a.md")],
                          "sub": [tool("Write", file_path="src/a.txt", content="1")]})
    if healthy(run):
        check("自行派发被拦并说明原因", run.failed("没有启动"), run.results)
        check("agent 没有运行", not run.sent("[[script:sub]]", to="sub"))


if __name__ == "__main__":
    if not find_claude():
        print("SKIP 找不到 Claude Code 可执行文件（设置 CLAUDE_BIN 或安装 claude）")
        sys.exit(77)
    sys.exit(harness.main())
