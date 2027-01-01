#!/usr/bin/env bash
# agent-team 机器校验总入口：把"通过"从 LLM 叙述改为退出码裁决（诚实复审 item 1）。
#
# 用法:  bash pressure-test/verify/run-all.sh
# 退出码: 全过 0；任一失败 1。第 3 层需要 Claude Code 可执行文件，没有时明确标为"未运行"。
set -u
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LOGS="$(mktemp -d)"
trap 'rm -rf "$LOGS"' EXIT

# 三层互不依赖，并行跑、按顺序输出
python3 "$HERE/verify.py" >"$LOGS/1" 2>&1 & p1=$!
python3 "$HERE/verify_mechanism.py" >"$LOGS/2" 2>&1 & p2=$!
python3 "$HERE/test_runtime.py" >"$LOGS/3" 2>&1 & p3=$!
wait $p1; rc1=$?
wait $p2; rc2=$?
wait $p3; rc3=$?

layer() {
  echo "════════════════════════════════════════════════════════"
  echo " 第 $1 层：$2"
  echo "════════════════════════════════════════════════════════"
  cat "$LOGS/$1"
}
layer 1 "交付物存在性 + development 真跑 vitest"
layer 2 "编排机制完整性（防叙述造假）"
layer 3 "真实 Claude Code 运行时集成（本地假模型）"

echo "════════════════════════════════════════════════════════"
if [ "$rc1" -ne 0 ] || [ "$rc2" -ne 0 ] || { [ "$rc3" -ne 0 ] && [ "$rc3" -ne 77 ]; }; then
  echo " 总结果: ❌ 第1层=$rc1  第2层=$rc2  第3层=$rc3（退出码 1）"
  exit 1
fi
if [ "$rc3" -eq 77 ]; then
  echo " 总结果: ⚠️ 前两层通过，第 3 层未运行（没有 Claude Code）（退出码 0）"
else
  echo " 总结果: ✅ 三层全过（退出码 0）"
fi
