#!/usr/bin/env bash
# 单网段 IPv6 前缀换址演练：触发换址、查看终端实收 RA、查看上游路由。
# 用法: ./examples/drill.sh [RA服务地址]，默认本地 compose 映射端口。
set -euo pipefail

RA=${1:-http://localhost:8080}
UP="${UPSTREAM:-http://localhost:8081}"
TERM="${TERMINAL:-http://localhost:8082}"

j() { python3 -m json.tool; }

echo "########## 0. 健康检查 ##########"
curl -s "$RA/health"; echo
curl -s "$UP/health"; echo
curl -s "$TERM/health"; echo

echo "########## 1. 网管配置新旧 /64 前缀与各自通告寿命 ##########"
# 旧 preferred=8 valid=30；新 preferred=60 valid=300（新寿命明显长于旧剩余）
curl -s -X POST "$RA/admin/configure" -H 'Content-Type: application/json' -d '{
  "old_prefix": "2001:db8:aaaa::/64",
  "new_prefix": "2001:db8:bbbb::/64",
  "old_preferred_lifetime": 8,
  "old_valid_lifetime": 30,
  "new_preferred_lifetime": 60,
  "new_valid_lifetime": 300
}' | j
curl -s -X POST "$TERM/reset" >/dev/null

echo "########## 2. 切换前终端索取 RA：只收原通告（仅旧前缀） ##########"
curl -s -X POST "$TERM/solicit" | j

echo "########## 3.（可选）演示上游确认失败：开启故障注入再切换 ##########"
curl -s -X POST "$UP/control/reject-new?reject=true" >/dev/null
echo "-- 预期 502，且终端 RA 仍是原通告 --"
curl -s -w "\nHTTP %{http_code}\n" -X POST "$RA/renumber/start" || true
curl -s -X POST "$TERM/solicit" \
  | python3 -c 'import json,sys;d=json.load(sys.stdin);print("故障期间 RA 前缀数:",len(d["prefix_options"]),"阶段:",d["service_phase"])'
curl -s -X POST "$UP/control/reject-new?reject=false" >/dev/null

echo "########## 4. 正式触发换址：等待上游确认新路由 ##########"
curl -s -X POST "$RA/renumber/start" | j

echo "########## 5. 切换后终端实收 RA：双前缀，旧 preferred=0、valid 递减 ##########"
curl -s -X POST "$TERM/solicit" | j
echo "-- 终端 SLAAC 地址状态（旧 deprecated 保旧会话，新 preferred 接新会话） --"
curl -s "$TERM/status" | j

echo "########## 6. 查看上游路由与清扫衔接（登记不起算寿命，未确认路由清扫保留） ##########"
curl -s "$UP/routes" | j
echo "-- 立即清扫：此时两条路由都已有 RA 保留确认且未到期，swept 应为空 --"
curl -s -X POST "$UP/routes/expire-sweep" | j

echo "########## 6b. 故障注入：上游保留封顶，验证通告不超出已确认期限 ##########"
curl -s -X POST "$UP/control/max-retention?seconds=5" >/dev/null
curl -s -X POST "$TERM/solicit" \
  | python3 -c 'import json,sys;d=json.load(sys.stdin);print("封顶后 RA 寿命:",[(o["prefix"],o["valid_lifetime"],o["preferred_lifetime"]) for o in d["prefix_options"]])'
curl -s "$RA/state" \
  | python3 -c 'import json,sys;d=json.load(sys.stdin);print("最近确认明细:",d["upstream_confirmation"]["last_confirmations"])'
curl -s -X POST "$UP/control/max-retention" >/dev/null   # 取消封顶

echo "########## 6c. 故障注入：保留确认失败，未确认则零寿命、有旧确认则沿用 ##########"
curl -s -X POST "$UP/control/commit-failure?fail=true" >/dev/null
curl -s -X POST "$TERM/solicit" \
  | python3 -c 'import json,sys;d=json.load(sys.stdin);print("确认失败后 RA 寿命:",[(o["prefix"],o["valid_lifetime"]) for o in d["prefix_options"]])'
curl -s -X POST "$UP/control/commit-failure?fail=false" >/dev/null

echo "########## 7. 发件箱：演示切换前生成未发送的 RA 遵守切换后规则 ##########"
# 重新配置回 stable 以便制造"切换前暂存"场景
curl -s -X POST "$RA/admin/configure" -H 'Content-Type: application/json' -d '{
  "old_prefix": "2001:db8:aaaa::/64",
  "new_prefix": "2001:db8:bbbb::/64",
  "old_preferred_lifetime": 8, "old_valid_lifetime": 30,
  "new_preferred_lifetime": 60, "new_valid_lifetime": 300
}' >/dev/null
curl -s -X POST "$TERM/solicit" >/dev/null   # 建立旧前缀寿命承诺
curl -s -X POST "$RA/outbox/stage" | j       # stable 期暂存
curl -s -X POST "$RA/renumber/start" >/dev/null
curl -s -X POST "$RA/outbox/flush" | j       # 切换后按当前规则重渲染发送

echo "########## 8. 等待旧前缀 valid 到期（约 30 秒），撤旧路由 ##########"
echo "睡眠 31 秒等待承诺到期..."; sleep 31
curl -s -X POST "$TERM/solicit" >/dev/null    # 触发惰性到期检查
curl -s "$RA/state" | j
echo "-- 到期后 RA 只剩新前缀 --"
curl -s -X POST "$TERM/solicit" | j
echo "-- 上游自身清扫：旧路由已 withdrawn；新路由确认未到期仍 active --"
curl -s -X POST "$UP/routes/expire-sweep" | j
curl -s "$UP/routes" | j
