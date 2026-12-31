#!/usr/bin/env bash
# nexus-escalate.sh — NEXUS 2.0 上报入口薄壳（任务 2612300122）
# 真实现是包里的 nexusos_xdr.escalation.main()，这里只转发，不写第二套逻辑（照 sensitive-ops.sh 模式）。
# 用法：nexus-escalate.sh <事件类型> <内容文本> [--from <agent>] [--loop <loop_id>] [--task <task_id>]
#       nexus-escalate.sh --status [ticket_id] | --ack <ticket_id> | --resolve <ticket_id> <备注>
set -u
A="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$A/pypi/nexusos-xdr/src"
export PYTHONPATH="$SRC${PYTHONPATH:+:$PYTHONPATH}"
exec python3 -m nexusos_xdr.escalation "$@"
