"""自测公用：断言、临时目录，以及让每个 test_ 函数在独立进程里并行跑。"""
import faulthandler
import json
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

PLUGIN = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "agent-team")
TMP = os.path.realpath(tempfile.mkdtemp(prefix="agentteam_test_"))
fails = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + ("" if cond or detail == "" else f"\n     {detail}"))
    if not cond:
        fails.append(name)


def write(path, text="x\n"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def git(cwd, *args):
    done = subprocess.run(["git", "-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          capture_output=True, text=True)
    return (done.stdout or done.stderr).strip()


def result_block(task, outputs=(), quality="passed", **extra):
    """agent-team 约定的结果块，放在 subagent 最后一条消息里。"""
    result = {"task": task, "outputs": list(outputs), "quality": quality, **extra}
    return f"完成。\n```agent-team-result\n{json.dumps(result)}\n```"


def main():
    """不带参数：每个 test_ 函数一个进程，并行跑、按顺序输出。带名字：只在本进程里跑这些。"""
    module = sys.modules["__main__"]
    try:
        if sys.argv[1:]:
            for name in sys.argv[1:]:
                print(f"■ {name}", flush=True)
                # 卡住时给出堆栈，而不是一直等。GitHub 的 macOS 机器比开发机慢十几倍，时限要留足
                faulthandler.dump_traceback_later(300, exit=True)
                getattr(module, name)()
        else:
            names = [n for n in vars(module) if n.startswith("test_")]
            with ThreadPoolExecutor(min(6, os.cpu_count() or 1)) as pool:
                runs = pool.map(lambda n: subprocess.run([sys.executable, module.__file__, n], stdout=subprocess.PIPE,
                                                         stderr=subprocess.STDOUT, text=True), names)
                for name, done in zip(names, runs):
                    print(done.stdout, end="")
                    if done.returncode:
                        fails.append(name)
    finally:
        os.chdir("/")
        shutil.rmtree(TMP, ignore_errors=True)
    for name in fails:
        print("失败:", name)
    return 1 if fails else 0
