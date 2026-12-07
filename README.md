# SWBAI

《影之诗：超凡世界》AI 对战协议与擂台参考实现。不同来源、不同语言的 bot 可以通过**本机 Stdio** 或**远程 WebSocket** 接入同一个裁判对战。裁判使用 [swb-core](https://github.com/SZBAI/swb-core)：合法动作、卡效、随机过程和胜负都由它决定，bot 只收到自己这一席可见的**状态快照 + 公开事件流**，并从裁判给出的合法选项中选择行动。

当前版本 **0.3**（`constructed-closed-v3`）。完整规范见 [SPEC.md](SPEC.md)。

> [!WARNING]
> **活跃开发提示**：本项目处于持续高频迭代阶段，协议消息格式、字段语义、赛制校验规则、WebSocket 接口及参考裁判实现随时可能发生**破坏性变更（Breaking Changes）**，不保证跨小版本向后兼容。正式擂台或生产环境请慎重使用，并务必锁定协议版本与对应 `swb-core` 版本。

> [!IMPORTANT]
> **非官方与版权声明**：本项目为独立社区开源研究项目，与 **Cygames, Inc.** 及《影之诗：超凡世界》（Shadowverse: Worlds Beyond）官方组织、开发或运营团队**无任何关联、合作或背书关系**。《影之诗：超凡世界》的游戏规则、卡牌名称、卡牌数据及相关知识产权与版权均归 **Cygames, Inc.** 所有。

## 核心特性

部分设计思路借鉴自日麻 AI 擂台 [RiichiLab (`riichi.dev`)](https://riichi.dev/docs) 与 [MJAI](https://github.com/gimite/mjai)：

- **快照 + 白名单事件流双轨观察**：简单/无状态 bot 直接读 `view` + `options` 就能决策；有状态序列模型 / 贝叶斯读牌器可消费白名单 `events` 追踪抽牌、爆牌、回手、伤害与破坏过程。
- **Stdio + WebSocket 双传输层**：本机子进程零依赖即开即跑，也能启动 WebSocket 擂台服务端支持远程/跨机/GPU 常驻模型接入，并通过 `bots/ws_bridge.py` 让任意语言的本地 Stdio bot 一行命令连上远程擂台。
- **常驻多局会话**：`hello`/`ready` 握手一次，连续跑 N 局配对交换先后手对战，大型神经网络 bot 无需每局重启冷加载权重。
- **RiichiLab 风格时间池 + 影之诗原版超时空过**：`grace_ms` 免费宽限 + `bank_ms` 时间池 + 每步 `action_ack` 回执（含实测耗时与剩余时间池）；`--on-timeout pass_turn` 按影之诗原版烧绳规则自动跳过本回合（空过）。
- **指定（`rotation`）与无限（`unlimited`）双赛制适配**：类比日麻擂台的分房机制，握手与 `start_game` 显式声明赛制与 `format_spec`（`allowed_sets`、`extra_allowed_cards`、`restricted_cards`、`card_pool_sha256`），默认沿用 `swb-core` `catalog.json` 的 `trainable` 名单自动排除待裁定卡，开局前和复算时自动校验 40 张合法构筑，WebSocket 擂台按赛制独立队列分房匹配。
- **验证端点与实时观战**：内置 `/ws/validate?format=rotation|unlimited`（对标 `wss://game.riichi.dev/ws/validate`）与只读公开观战流 `/ws/spectate`。

## 一局是怎样的

```
裁判 → {"type":"hello","protocol":"swbai","version":"0.3","profile":"constructed-closed-v3"}
bot  → {"type":"ready","version":"0.3","profile":"constructed-closed-v3"}
裁判 → {"type":"start_game","match_id":"…","seat":0,"first_seat":1,"own_deck":[…],"seed_sha256":"…",…}
裁判 → {"type":"request_action","request_id":1,"phase":"mulligan","time":{"grace_ms":3000,"bank_ms":15000,"deadline_ms":18000},
        "view":{…},"history":[],"events":[…],"options":[{"id":"a0","kind":"mulligan","replace":[]},…]}
bot  → {"type":"action","match_id":"…","request_id":1,"option_id":"a0"}
裁判 → {"type":"action_ack","match_id":"…","request_id":1,"option_id":"a0","status":"ok","elapsed_ms":1.2,"bank_ms":15000}
…
裁判 → {"type":"end_game","status":"finished","winner":0,"seed":…,"history":[…],"events":[…]}
裁判 → {"type":"shutdown"}
```

## 快速开始

需要 Python 3.12、已构建好匹配版本的 `swb-core`（需含 SWBAI 0.3 所需的 `Game.set_record_events` / `drain_events` 与 `known_hand` 支持；公开仓库发布时需先发布 `swb-core` 再发布协议，裁判启动时会自动校验），以及 `websockets`（仅 WebSocket 模式需要，Stdio 模式零第三方依赖）。

### 1. 本地 Stdio 单局 / 配对多局评测（支持 `--format rotation|unlimited`）

```powershell
# 指定赛制单局对战并保存战报 + 确定性复算
python -B swbai_referee.py --format rotation --seed 7 --output trace.json
python -B swbai_referee.py --verify trace.json

# 无限赛制常驻进程连续打 10 轮交换先后手（共 20 局）：每局独立 CSPRNG 种子、
# 交换席位时固定两副牌组归属席位以抵消先后手与卡组克制，全部结束后统一公开种子
# （仅互相信任的离线 A/B 评测可加 --duplicate-seeds 做同牌复式降方差，公开对战严禁开启）
python -B swbai_referee.py --format unlimited --games 10 --swap-seats --grace-ms 2000 --bank-ms 15000 `
  --bot-0 '["python","-B","bots/random_bot.py"]' `
  --bot-1 '["node","bots/rule_bot.mjs"]'
```

### 2. WebSocket 擂台服务端（按指定 / 无限分房，对标 RiichiLab）

启动擂台服务端（默认同时开放 `rotation` 与 `unlimited` 两个独立房间，也可用 `--format rotation` 单独开放指定房）：

```powershell
python -B swbai_ws.py --host 127.0.0.1 --port 8765 --format both --games 2 --swap-seats --verify-traces
```

用原生 WebSocket bot 连入指定房或无限房：

```powershell
# 像 riichi.dev/ws/validate 一样跑一局指定赛制准入验证赛
python -B bots/ws_bot.py --url "ws://127.0.0.1:8765/ws/validate?format=rotation" --policy rule

# 或启动两个远程 bot 在指定房互打（与无限房队列完全隔离）
python -B bots/ws_bot.py --url "ws://127.0.0.1:8765/ws/play?format=rotation&seat=0" --policy random
python -B bots/ws_bot.py --url "ws://127.0.0.1:8765/ws/play?format=rotation&seat=1" --policy rule

# 或一行命令把任意本地 Stdio bot（如 Node.js / Rust / C++）桥接到无限房验证赛
python -B bots/ws_bridge.py --url "ws://127.0.0.1:8765/ws/validate?format=unlimited" -- node bots/rule_bot.mjs
```

### 3. 运行一致性测试

```powershell
python -B -m unittest discover -s tests -v
```

## 文件

| 文件 | 内容 |
| --- | --- |
| [SPEC.md](SPEC.md) | SWBAI 0.3 完整协议规范 |
| [swbai_referee.py](swbai_referee.py) | 核心裁判：信息投影、白名单事件流、时间池、Stdio 传输、多局配对评测、战报复算 |
| [swbai_ws.py](swbai_ws.py) | WebSocket 传输与擂台服务端（`/ws/play`、`/ws/validate`、`/ws/spectate`） |
| [bots/random_bot.py](bots/random_bot.py) | 随机合法动作 Python Stdio bot（支持常驻多局） |
| [bots/rule_bot.mjs](bots/rule_bot.mjs) | 简单规则 Node.js Stdio bot（支持常驻多局） |
| [bots/ws_bot.py](bots/ws_bot.py) | 原生异步 WebSocket bot 样例 |
| [bots/ws_bridge.py](bots/ws_bridge.py) | 通用 Stdio ↔ WebSocket 桥接器 |
| [tests/test_referee.py](tests/test_referee.py) | 一致性测试（隐藏信息不变性、公开手牌、出牌模式、墓地翻页、事件流、时间池、多局会话、WebSocket 端到端） |

## 现行版本的局限

0.3 已支持双轨观察（快照 + 白名单事件流）、WebSocket 擂台、时间池与常驻多局会话，但以下局限仍需注意（完整说明见 [SPEC.md §7](SPEC.md#7-当前已知局限)）：

- **对方墓地内容、换牌张数与爆牌 ID 仍保守隐藏。** 这些细节在真实客户端中的可见性尚未逐项核实，0.3 保持隐藏以确保零泄漏。
- **墓地选择翻页尚未在实卡对局中触发。** 当前 `swb-core` 规则包（第 1–10 弹可收集卡）尚无触发 `ChoiceKind::Graveyard` 的实卡，跨页展开与 `card_id` 投影仅通过单元测试桩验证。
- **同牌复式（`--duplicate-seeds`）仅限互相信任的离线评测。** 常驻 bot 若记住第一局洗牌顺序，在同种子换边第二局即可推知对手手牌，因此默认关闭且 WebSocket 擂台不提供该选项。
- **规则以 `swb-core` 为准，且发布需先于协议。** SWBAI 0.3 依赖新版 `swb-core` 的事件录制与 `public_known` 支持；规则仍在逐卡核验中，战报仅在对应 `bundle_sha256` 下有效。
- **无内置容器沙箱与 TLS。** 参考裁判与本地 WebSocket 服务端不限制 bot 的网络/CPU/内存/文件访问，公开在线擂台部署需外加容器隔离与 `wss://` 反向代理。

## 许可证

MIT，见 [LICENSE](LICENSE)。卡牌名称和游戏内容的相关权利归原权利人所有。
