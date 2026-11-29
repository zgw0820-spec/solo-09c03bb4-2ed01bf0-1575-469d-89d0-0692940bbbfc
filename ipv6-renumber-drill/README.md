# IPv6 单网段前缀换址演练（FastAPI + Docker Compose）

模拟园区更换 IPv6 /64 前缀的一轮完整演练。核心目标：**旧地址上的已有会话在旧前缀
到期前仍走原路，新会话使用新前缀**。包含三个容器服务：

| 服务 | 端口 | 职责 |
| --- | --- | --- |
| `upstream` | 8081 | 本地上游路由模拟器：维护上游路由表，确认/拒绝新路由，撤路 |
| `ra-service` | 8080 | 网关侧 RA 服务：换址状态机、寿命承诺、渲染真实 ICMPv6 RA 二进制 |
| `terminal` | 8082 | 能解码 RA 的终端：只信任 RA 原始字节，本地按 RFC 解码并维护 SLAAC 地址 |

## 设计要点

### 真实 RA 报文，而非 JSON 假装

`common/ra_codec.py` 按 RFC 4861（RA 固定头）与 RFC 4862（前缀信息选项）实现
ICMPv6 RA 的二进制编码/解码，含 IPv6 伪首部 ICMPv6 校验和。容器内用 HTTP 承载
报文（`ra_hex`），终端**忽略服务端给的 decoded 字段，只取原始字节自行解码**，
校验和错误或结构非法的 RA 直接丢弃。

### 换址状态机（`ra_service/state.py`）

```
stable ──(上游确认新路由)──> switched ──(旧前缀 valid 到期)──> completed
```

- **stable**：RA 仅含旧前缀，寿命取网管配置，但实发前必须先获得上游保留确认。
- **switched**：同一份 RA 同时携带
  - 新前缀：preferred/valid 按网管配置，从首次实发起按 wall-clock 递减；
  - 旧前缀：`preferred_lifetime` 恒为 **0**（地址立即降级 deprecated，旧会话
    仍可用、不再新建连接），`valid_lifetime` 按**切换前实发通告承诺的最晚到期
    时刻**单调递减，切换后任何通告不得延长。
- **completed**：旧前缀 valid 到期，调用上游 DELETE 撤旧路由，RA 只剩新前缀。

### 清扫与通告的寿命衔接（核心修复）

上游的到期清扫曾从**路由登记时刻**起算寿命，会在 RA 承诺到期前撤掉旧路由，
甚至在首份新前缀 RA 发出前扫掉新路由。修复后的衔接规则：

1. **登记不起算寿命**：`POST /routes` 只建立/确认路由，`commit_expiry_mono`
   留空；未获得任何保留确认的路由，`expire-sweep` 一律保留（响应里的
   `retained_uncommitted` 可核对），因此"已确认但等首份 RA"的新路由不会被误撤。
2. **实发前逐路由确认**：网关每次实发 RA 前，按拟通告的 valid 秒数调用
   `POST /routes/{id}/commit`；上游按自身时钟记账，确认只延长不缩短，
   并可通过 `POST /control/max-retention?seconds=N` 统一封顶。
3. **通告不超出确认**：网关只按实际确认到的期限渲染 RA（`state.cap_view`）；
   确认失败但此前有确认时沿用最近一次确认，**从未获得确认时通告寿命为 0**。
4. **两套到期时刻解耦**：状态机的"切换前承诺到期"决定何时撤旧（不受切换后
   短确认影响）；网关侧"最近确认到期"只用于 RA 渲染封顶。
5. **新前缀从首份实发起算**：`new_first_sent_at` 只在首份"实发且带正寿命"的
   RA 后记录；零确认产生的 0 寿命 RA 不做起算点。
6. **到期能撤路**：`expire-sweep` 只撤"已确认且确认期限到期"的 active 路由；
   网关自身也在旧承诺到期时主动 DELETE。

### 关键规则的落实

1. **上游确认闸门**：`POST /renumber/start` 先向上游申请新路由，只有收到
   `accepted=true` 的确认才 `switch()`；确认未到/失败（HTTP 非 201、连接错误、
   故障注入）一律保持 stable，终端继续收到原通告。
2. **旧 valid 承诺不可延长**：切换前每次实发 RA 刷新
   `old_commit_expiry = 发送时刻 + 当时实发 valid`；切换后 valid 永远由
   `old_commit_expiry - now` 计算，只减不增。
3. **切换前生成未发送的 RA**：`outbox` 暂存的只记录"生成意图与当时阶段"，
   不保存旧字节；切换后 flush 时走与即时发送相同的完整管线（上游确认 →
   封顶 → 按发送时刻权威状态重渲染），因此同样遵守 switched 规则。
4. **到期撤路**：每次请求惰性检查到期（也可 `POST /admin/tick` 主动驱动），
   到期即转 completed 并 DELETE 上游旧路由。

## 启动

```bash
docker compose up --build
```

## API 示例

### 1. 网管配置新旧前缀及各自通告寿命

```bash
curl -s -X POST http://localhost:8080/admin/configure \
  -H 'Content-Type: application/json' -d '{
    "old_prefix": "2001:db8:aaaa::/64",
    "new_prefix": "2001:db8:bbbb::/64",
    "old_preferred_lifetime": 8,
    "old_valid_lifetime": 30,
    "new_preferred_lifetime": 60,
    "new_valid_lifetime": 300
  }'
```

### 2. 终端索取并本地解码 RA（切换前只有旧前缀）

```bash
curl -s -X POST http://localhost:8082/solicit
curl http://localhost:8082/status          # SLAAC 地址与状态
curl http://localhost:8082/ra-history      # 历次实收 RA（含原始字节）
```

### 3. 触发换址（内部先等上游确认）

```bash
# 故障注入（可选）：上游拒绝确认，切换应返回 502 且 RA 维持原样
curl -X POST "http://localhost:8081/control/reject-new?reject=true"
curl -X POST http://localhost:8080/renumber/start     # 预期 502
curl -X POST "http://localhost:8081/control/reject-new?reject=false"

# 正式切换
curl -X POST http://localhost:8080/renumber/start
```

### 4. 查看切换后实收 RA（双前缀，旧 preferred=0、valid 递减）

```bash
curl -X POST http://localhost:8082/solicit
curl http://localhost:8080/state           # 状态机视图、旧前缀剩余秒数、撤路事件
```

### 5. 查看上游路由与清扫衔接

```bash
# 路由记录含 committed / commit_expiry_mono / valid_remaining_seconds
curl http://localhost:8081/routes | python3 -m json.tool
# 手动驱动上游清扫：只撤"已确认且到期"的路由；
# 从未确认的路由（如等首份 RA 的新路由）出现在 retained_uncommitted
curl -X POST http://localhost:8081/routes/expire-sweep
```

### 5b. 故障注入：上游保留封顶 / 确认失败（验证通告不超出确认）

```bash
# 上游把每次保留确认统一封顶为 5 秒：网关 RA 的 valid 不得超过 5
curl -X POST "http://localhost:8081/control/max-retention?seconds=5"
curl -X POST http://localhost:8082/solicit
curl http://localhost:8080/state     # upstream_confirmation 里可见 capped=true
curl -X POST http://localhost:8081/control/max-retention   # 取消封顶

# 确认故障：未获新确认时沿用旧确认；从未确认则 RA 寿命为 0
curl -X POST "http://localhost:8081/control/commit-failure?fail=true"
curl -X POST http://localhost:8082/solicit
curl -X POST "http://localhost:8081/control/commit-failure?fail=false"
```

### 6. 发件箱（切换前生成未发送的 RA）

```bash
curl -X POST http://localhost:8080/outbox/stage   # stable 期暂存
curl -X POST http://localhost:8080/renumber/start
curl -X POST http://localhost:8080/outbox/flush   # 按 switched 规则重渲染发送
```

### 7. 独立解码任意 RA 十六进制

```bash
HEX=$(curl -s http://localhost:8080/ra | python3 -c 'import json,sys;print(json.load(sys.stdin)["ra_hex"])')
curl -X POST http://localhost:8082/decode -H 'Content-Type: application/json' \
  -d "{\"ra_hex\":\"$HEX\"}"
```

一键脚本（含 30 秒到期等待，跑完整生命周期）：

```bash
./examples/drill.sh
```

## 本地测试（无需 Docker）

```bash
pip install -r requirements.txt
PYTHONPATH=. python3 -m unittest discover -s tests -v
```

- `tests/test_ra_codec.py`：RA 编解码、独立实现的校验和复核、坏报文拒绝。
- `tests/test_state_machine.py`：状态机全部寿命规则（含旧 valid 只减不增、
  新前缀首发起算、0 寿命 RA 不起算、`cap_view` 零确认/封顶规则）。
- `tests/test_upstream.py`：登记不起算寿命、commit 记账与只延长不缩短、
  封顶与故障注入、清扫保留未确认路由、到期撤路。
- `tests/test_integration.py`：三服务 ASGI 内存组网的端到端流程，覆盖上游
  失败保护、切换形态、发件箱重渲染、到期撤路、清扫衔接、确认封顶/失败回退、
  零确认零通告、终端地址状态迁移。

## 需求对照

| 需求 | 实现位置 |
| --- | --- |
| 网管填新旧 /64 前缀及各自通告寿命 | `POST /admin/configure`，`state.PrefixPlan` 校验 |
| 收到上游新路由可用确认才启用新前缀 | `ra_service/app.py start_renumber()` 确认闸门 |
| 确认未到/失败时终端仍收原通告 | 故障注入测试 + 失败保持 stable |
| 切换后同一份 RA 给新首选前缀、旧首选置零 | `state.render_prefixes()` switched 分支 |
| 旧 valid 按实发承诺最晚到期时刻递减、到期才撤路 | `old_commit_expiry` + `tick_expiry` + 上游 DELETE |
| 清扫把路由保留到实发 RA 承诺的有效期结束、到期能撤 | 上游 `commit`/`expire-sweep`：未确认保留、已确认到期才撤 |
| 已确认新路由等首份新前缀 RA 时保留，寿命从首发实发起算 | 登记不记账 + `retained_uncommitted` + `new_first_sent_at` |
| 通告不得超出上游已确认期限（未确认则 0 寿命） | `_commit_retention` + `state.cap_view` + 封顶/失败注入 |
| 换址后旧前缀沿用切换前实发承诺的最晚期限 | 状态机 `old_commit_expiry` 与确认到期双字段解耦 |
| 切换前生成未发送的 RA 遵守切换后规则 | `outbox.stage/flush` 走完整确认管线后重渲染 |
| Docker Compose 启动 | `docker-compose.yml` + 共享 `Dockerfile` |
| 触发换址/查看实收 RA/查看上游路由 API 示例 | 本文件 + `examples/drill.sh` |

## 简化与边界

- 演练固定单 /64 网段、固定链路本地伪源/目的地址，仅用于 ICMPv6 校验和；
  不经过真实内核 ICMPv6 套接字与邻居发现。
- 时间基于 `time.monotonic()`；测试通过打桩时钟加速寿命到期。
- RA 仅实现前缀信息选项（Type 3），遇到其他选项类型显式报错而非静默忽略。
