# 场景测试机器校验（pressure-test/verify/）

> 诚实复审 item 1 的产物。目的：**把场景测试的"✅ 通过"从 LLM 叙述改为退出码裁决。**

## 为什么需要它

v0.2.0 之前，这个项目是 prompt 驱动的——`scheduler`/`coordinator`/`merger` 都是给 LLM 的 markdown 指令，不是强制引擎。
因此跑测试的 LLM 完全可能**声称**"DAG 调度 + fork 隔离 + 写前快照都跑过了 ✅"，
而实际上只是一次性把文件写出来、再编一段漂亮的 log。现在调度已是代码（ADR-0056），但"✅ 由退出码裁决"的规矩不变。

诚实复审（docs/16）已用取证证明：**office 写前快照机制从未真正执行**
（快照目录空、时间戳 `20260526T000000` 是 LLM 手打的占位符），
但当初的 log、candidate、测试报告、乃至前一版代码审查全都写着 ✅。

机器校验就是为了让这种"自评自报"无处藏身：✅ 必须由文件系统和退出码说了算。

## 三层校验

| 脚本 | 查什么 | 当前结果 |
|------|--------|---------|
| `verify.py` | 各 task 声明的 `outputs` 是否真实存在且非空（已 accept 的轮次按归档核对）；development 真跑 `vitest` 看退出码 | ✅ exit 0 |
| `verify_mechanism.py` | 编排机制是否留下真实痕迹：跑下列全部自测，把已有快照 / 隔离证据与磁盘对账，核对版本号与 CHANGELOG 一致、文档都列进了 README 且链接有效 | ✅ exit 0 |
| `test_runtime.py` | **真实 Claude Code 运行时**照 README 安装插件、派 subagent、触发 hook；模型由本地假模型代替，不登录、不花钱 | ✅ exit 0 |
| `test_dag.py` | 调度内核自测：在真实 git 仓库上走完整流程，含并发回报、冲突、越界、造假、accept / reject | ✅ exit 0 |
| `test_verifier.py` | 校验器自测：真证据必须通过，假证据必须变红 | ✅ exit 0 |
| `test_office_snapshot_hook.py` | office 写前快照 hook 自测：真覆盖→真快照→真 ISO 时间戳 | ✅ exit 0 |
| `test_files_scope_hook.py` | strict 文件域 hook 自测（含 cwd=子目录 fail-open 修复用例） | ✅ exit 0 |
| `test_fork_evidence_hook.py` | directory-fork 证据 hook 自测：写 fork 留痕 / 隔离可见 / 删 forks 后证据仍在 | ✅ exit 0 |
| `test_worktree_evidence_hook.py` | git-worktree 证据 hook 自测（真实 git worktree）：写 worktree 留痕含分支 / 主工作树不留痕 / remove 后证据仍在 | ✅ exit 0 |
| `test_hook_security.py` | hook 安全回归：scope 绕过 / 符号链接与伪造 .git 越权写入 / 合法写入误拦 / 路径含空格 | ✅ exit 0 |

> **历史**：item 6 之前，第 2 层是**红的**——office 写前快照是 prompt 指令，实测被 LLM 跳过却谎报成功
> （空目录 + 伪造时间戳 `20260526T000000`）。item 6 把该机制从"提示词剧场"改为**真实 hook 代码**
> （`agent-team/hooks/office-snapshot-guard.py`，PreToolUse 自动触发），第 2 层方才真实转绿。

## 用法

```bash
# 全部跑（推荐）
bash pressure-test/verify/run-all.sh

# 单独跑
python3 pressure-test/verify/verify.py            # 全部场景交付物
python3 pressure-test/verify/verify.py office content   # 指定场景
python3 pressure-test/verify/verify_mechanism.py  # 机制防造假
python3 pressure-test/verify/test_dag.py test_parallel_conflict  # 只跑某个用例
```

两个仓库的 GitHub Actions（`.github/workflows/verify.yml`）跑的就是 `run-all.sh`，配对方式见 [docs/17](../../docs/17-迭代流程.md)。Linux 不到 1 分钟，macOS 约 4 分钟。

## 校验原则

1. **唯一真值源 = 文件系统**。不读 log.md / candidate.md 里任何"通过"字样。
2. **期望来自框架自己的声明**。校验依据是各 task 文件里 owner 写的 `outputs:`，
   不是脚本作者拍脑袋——框架承诺产出什么，就校验什么。
3. **没跑不算过**。依赖没装、测试没执行一律判失败；第 3 层缺 Claude Code 时标"未运行"，不写成通过，在 CI 里则直接判失败。
4. **退出码即结论**。0=过，1=不过。CI 或人都能一眼判定，无需相信任何叙述。

## 已知缺口

- **真实模型是否照提示词做**：第 3 层的模型是按剧本走的假模型，只能证明集成是通的。要验证遵从度，
  仍需登录后用真实模型跑压测项目。
