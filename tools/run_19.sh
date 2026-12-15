#!/usr/bin/env bash
# 19 路一键测试：receiver 在上位机（192.168.1.10），sender 在本机和三块 T510 板。
# 用法：./tools/run_19.sh [--frames N] [--rate-hz N] [--only sim|boards|all]
#
# 前提：已配置 SSH 免密 mxz@192.168.1.10 和 petalinux@192.168.1.10[2-4]
ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
UPPER=mxz@192.168.1.10
FRAMES=1000; RATE=200; ONLY=all; [ "$RATE" -gt 0 ] || RATE=200; TS=$(date +%Y%m%d_%H%M%S)
# 本机配置路径（绝对）
LOCAL_CONFIGS="--config $ROOT/configs/sim-16.conf --config $ROOT/configs/ps-boards.conf --expect-modules 19"
# 上位机配置路径（相对 ~/cmb/）
UPPER_CONFIGS="--config configs/sim-16.conf --config configs/ps-boards.conf --expect-modules 19"

# 解析参数
prev=""
for arg in "$@"; do
  case "$prev" in
    --frames)   FRAMES=$arg ;;
    --rate-hz)  RATE=$arg ;;
    --only)     ONLY=$arg ;;
  esac
  prev=""
  case "$arg" in --frames|--rate-hz|--only) prev=$arg ;; esac
done

C_LOCAL="$LOCAL_CONFIGS --frames $FRAMES --rate-hz $RATE"
C_UPPER="$UPPER_CONFIGS --frames $FRAMES --rate-hz $RATE"
[ "$ONLY" != all ] && C_LOCAL="$C_LOCAL --only $ONLY" && C_UPPER="$C_UPPER --only $ONLY"
OUT=/tmp/cmb-${TS}

echo "=== CMB 19-路测试 ${TS} ==="
echo "frames=$FRAMES rate=${RATE}Hz only=$ONLY  output(上位机)=${OUT}"

# --- 推送最新配置到上位机 ---
scp -q "$ROOT/configs/sim-16.conf" "$ROOT/configs/ps-boards.conf" "${UPPER}:~/cmb/configs/"

# --- 在上位机起 receiver，把日志打到 OUT.log ---
ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new "$UPPER" bash -s <<REMOTE
set -e
rm -rf "${OUT}" "${OUT}.log"
mkdir -p "${OUT}"
cd ~/cmb
nohup python3 tools/run_multi_host.py --role receiver ${C_UPPER} \
    --output "${OUT}" > "${OUT}.log" 2>&1 </dev/null &
echo "pid=\$!"
REMOTE

# --- 等待 receiver 就绪 ---
echo -n "等待 receiver 就绪（最多 60 秒）..."
ok=0
for i in $(seq 1 60); do
  sleep 1
  echo -n "."
  if ssh -o BatchMode=yes -o ConnectTimeout=3 "$UPPER" "grep -q 'ready:' '${OUT}.log' 2>/dev/null"; then
    ok=1; break
  fi
done
echo ""
if [ "$ok" -eq 0 ]; then
  echo "ERROR: receiver 未就绪，日志："
  ssh -o BatchMode=yes "$UPPER" "tail -5 '${OUT}.log' 2>/dev/null" || true
  exit 1
fi
ssh -o BatchMode=yes "$UPPER" "grep 'ready:' '${OUT}.log'"

# --- 本机发 sender（板子通过 SSH 触发）---
echo "--- sender 发送中 ---"
cd "$ROOT"
python3 tools/run_multi_host.py --role sender $C_LOCAL --generate --output /tmp/cmb-sender-${TS} \
  | python3 -c "
import json,sys
d=json.load(sys.stdin)
print('sender status:', d.get('status'))
failed=[r for r in d.get('results',[]) if r['exit']!=0]
for r in failed: print(f'  FAIL module {r[\"module_id\"]} exit={r[\"exit\"]}')
"

# --- 等待 receiver 结束 ---
WAIT=$(( FRAMES / RATE + 180 ))
echo -n "等待 receiver 结束（最多 ${WAIT} 秒）..."
for i in $(seq 1 "$WAIT"); do
  sleep 1; echo -n "."
  if ssh -o BatchMode=yes "$UPPER" "! pgrep -x receiver >/dev/null"; then break; fi
done
echo ""

# --- 在上位机生成报告 ---
echo "--- 生成报告 ---"
ssh -o BatchMode=yes "$UPPER" bash -s <<REMOTE
set -e
cd ~/cmb
python3 tools/run_multi_host.py --role prepare ${C_UPPER} --source-dir "${OUT}/src" >/dev/null
python3 tools/run_multi_host.py --role report  ${C_UPPER} --source-dir "${OUT}/src" --output "${OUT}"
REMOTE
