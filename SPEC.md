# SWBAI 0.3 协议

SWBAI 是《影之诗：超凡世界》对战 AI 与裁判之间的协议。不同来源、不同语言的 bot 可以通过本机标准输入输出或远程 WebSocket 接入同一个裁判对战。裁判以 [swb-core](https://github.com/SZBAI/swb-core) 为唯一规则实现：合法动作由它生成、卡效和随机过程由它执行、胜负由它判定。bot 只负责从裁判给出的选项里挑一个。

设计借鉴日麻 AI 擂台 [RiichiLab (`riichi.dev`)](https://riichi.dev/docs) 与 [MJAI](https://github.com/gimite/mjai)：裁判驱动、请求绑定、分席可见性、**快照 + 白名单事件流双轨观察**、**免费宽限 + 时间池**、`action_ack` 回执、常驻会话多局对战，以及 Stdio / WebSocket 双传输层。

- 协议标识：`protocol = "swbai"`，`version = "0.3"`，`profile = "constructed-closed-v3"`（双人、闭牌组构筑）。
- 赛制区分：`format = "rotation"`（指定 / 轮替）或 `"unlimited"`（无限），类比麻将擂台的「半庄/东风」分房——同一消息结构下按卡池、禁限表与读牌先验隔离匹配与校验（未来双选 `2pick` 或公开卡表赛制则通过独立 `profile` 区分，类比麻将的三人/四人房）。
- 参考实现：[`swbai_referee.py`](swbai_referee.py)（核心裁判 + Stdio + 多局评测）、[`swbai_ws.py`](swbai_ws.py)（WebSocket 传输与擂台服务端）。
- 一致性测试：[`tests/test_referee.py`](tests/test_referee.py)。

## 1. 传输（Stdio 与 WebSocket 统一）

SWBAI 0.3 在同一消息协议之上定义两种传输层，裁判可在同一局内混用（例如 `seat 0` 走 Stdio、`seat 1` 走 WebSocket）：

### 1.1 本地 Stdio（JSON Lines）

- 一局或一轮多局对战启动两个 bot 进程，每个进程只收自己这一席的消息。裁判写 bot 的 `stdin`，读 bot 的 `stdout`。
- 每帧一个 UTF-8 JSON 对象，占一行，发送后立即刷新。接收端接受 LF 或 CRLF。单帧上限 131,072 字节（含行尾）。重复键、`NaN`/`Infinity`、非对象帧均视为格式错误。
- 调试输出写 `stderr`，裁判不读。

### 1.2 远程 WebSocket（JSON Text Frames）

- 每条 WebSocket **文本帧**承载一个完整 UTF-8 JSON 对象（不要求换行符，单帧上限 131,072 字节；拒绝二进制帧、重复键、`NaN`/`Infinity`、非对象帧）。
- 可选 Bearer Token 鉴权：服务端启用令牌时，客户端在握手请求头携带 `Authorization: Bearer <token>`（或查询参数 `?token=<token>`）。
- 擂台服务端（`swbai_ws.py`）提供按赛制分房的三个端点（对标 RiichiLab）：
  - `/ws/play?format=rotation|unlimited`（可选 `&seat=0|1`）：双 bot 在对应赛制房间内自动配对并运行单局或多局交换先后手赛程；指定房与无限房队列完全隔离；
  - `/ws/validate?format=rotation|unlimited`：新 bot 接入后与服务端内置基准 bot 在对应赛制下打一局验证赛，结束后发送 `validation_result` 结论；
  - `/ws/spectate[?format=rotation|unlimited]`：只读公开观战流，可按赛制筛选，实时广播 `spectate_start`、`spectate_update`、`spectate_end`（严格不含双方隐藏手牌与牌库）。
- 任何本地 Stdio bot 都可通过 [`bots/ws_bridge.py`](bots/ws_bridge.py) 零改动桥接到 WebSocket 擂台。

### 1.3 通用约定

- 字段名和枚举值区分大小写。bot 应忽略不认识的字段和消息类型，便于小版本扩展。消息布局的破坏性变更会升协议版本。
- 同一席同一时刻最多一个待回复请求。

## 2. 会话生命周期（支持常驻多局）

```
裁判 → bot   hello
bot  → 裁判  ready
─── 以下可重复 1 或 N 局（无需重启模型进程） ───
裁判 → bot   start_game
裁判 → bot   request_action   （零或多次）
bot  → 裁判  action           （每个 request_action 恰好一条）
裁判 → bot   action_ack       （每条 action 或超时回退后立即返回）
裁判 → bot   end_game
────────────────────────────────────────────
裁判 → bot   shutdown         （全部赛程结束）
```

bot 只发送 `ready` 和 `action` 两种消息。单局短命 bot 仍可在收到 `end_game` 后退出；常驻 bot（如已加载神经网络权重的进程或 WebSocket 客户端）应循环处理后续 `start_game`，直到收到 `shutdown` 或流结束。

| 方向 | `type` | 字段 |
| --- | --- | --- |
| 裁判 → bot | `hello` | `protocol`、`version`、`profile`、`format`（`rotation` / `unlimited`）、`card_pool_sha256` |
| bot → 裁判 | `ready` | 原样回显 `version`、`profile`（以及可选 `format`、`card_pool_sha256`；若回显值与裁判提供不符则判 `incompatible`） |
| 裁判 → bot | `start_game` | 见 §2.1 |
| 裁判 → bot | `request_action` | 见 §3 |
| bot → 裁判 | `action` | `match_id`、`request_id`（整数）、`option_id`（本次 `options` 中某个 `id`） |
| 裁判 → bot | `action_ack` | `match_id`、`request_id`、`option_id`、`status`（`ok` / `timeout_pass`）、`elapsed_ms`、`bank_ms` |
| 裁判 → bot | `end_game` | 见 §5 |
| 裁判 → bot | `shutdown` | 通知会话结束；多局赛程中延迟公开的种子在此随 `seeds: [{"match_id","seed"}, ...]` 一并公开 |
| 裁判 → bot（仅 `/ws/validate`） | `validation_result` | `passed`、`match_id`、`result`、`requests`、`fallbacks`、`max_latency_ms`（失败时附 `error_code`/`detail`） |

### 2.1 start_game

| 字段 | 含义 |
| --- | --- |
| `match_id` | 不透明字符串 |
| `format` | 赛制名称：`rotation`（指定）或 `unlimited`（无限） |
| `format_spec` | 完整卡池与组牌规则：`format`、`allowed_sets`（合法卡包 ID 列表）、`extra_allowed_cards`（复刻/特例卡）、`restricted_cards`（禁限表 `{card_id: max_copies}`，`0` 为禁卡）、`exclude_unruled`（默认 `true`，自动沿用 `catalog.json` 的 `trainable` 名单并将待裁定排除卡记为 `0` 禁用）、`deck_size`（40）、`max_copies`（3）、`card_pool_sha256`（合法卡池与禁限表哈希）。裁判开局前与战报复算时均据此校验双方卡组 |
| `seat` | 本席编号，`0` 或 `1`（多局交换先后手时同一 bot 在不同局可能拿到不同 `seat`） |
| `first_seat` | 先手席 |
| `classes` | 双方职业 ID，按席排列 |
| `own_deck` | 本席初始牌组，按卡牌 ID 排序，保留重复 |
| `ruleset_id` | `swb-core@<commit>` |
| `bundle_sha256`、`bundle_digest`、`card_catalog_sha256` | 规则包文件哈希、swb-core 计算的规则包摘要、卡表文件哈希 |
| `seed_sha256` | 种子承诺：`sha256("swbai-0.3:" + match_id + ":" + seed)` 的十六进制。种子在 `end_game` 中公开 |
| `time_control` | `grace_ms`、`bank_ms`、`bank_refill_ms`、`on_timeout`（`forfeit` 或 `pass_turn`） |

## 3. request_action 与时间控制

| 字段 | 含义 |
| --- | --- |
| `match_id`、`request_id` | `request_id` 每席每局从 1 开始递增 |
| `time` | `{"grace_ms", "bank_ms", "deadline_ms"}`：本次免费宽限时间、当前剩余时间池、硬截止时间（`grace_ms + bank_ms`） |
| `timeout_ms` | 等同于 `time.deadline_ms`，便于简单 bot 读取 |
| `turn` | 双方共用的回合计数 |
| `active_seat` | 当前回合归属。效果触发的选择可能由另一席决策，收件人始终是本次的决策者 |
| `phase` | `mulligan`、`main` 或 `awaiting_choice` |
| `prompt` | 仅 `awaiting_choice` 时有：swb-core 给出的选择提示文字（中文，仅供阅读，不保证稳定） |
| `view` | 本席可见状态快照，见 §4.1 |
| `history` | 自本席上一次收到消息以来发生的双方动作（公开部分），见 §4.3 |
| `events` | 自本席上一次收到消息以来发生的白名单事件流（按席投影），见 §4.4 |
| `options` | 合法动作列表，见 §3.1 |

**时间池扣减与超时规则**（混合 RiichiLab 时间池与影之诗原版空过机制）：回复耗时若不超过 `grace_ms`，不消耗 `bank_ms`；超出部分从 `bank_ms` 扣除。若配置了 `bank_refill_ms > 0`，每进入新回合按 `bank_refill_ms` 回充（不超过上限）。耗时超过 `deadline_ms` 时：
- `on_timeout = "forfeit"`（严格竞技模式）：按 `timeout` 判负并结束对局；
- `on_timeout = "pass_turn"`（影之诗原版空过模式，兼容别名 `fallback`）：
  - 若在 `mulligan` 阶段超时，自动全留起手；
  - 若在 `main` 阶段超时，立即执行 `end_turn` 跳过本回合（空过）；
  - 若在 `awaiting_choice` 阶段超时，以默认选项结算当前强制选择，并自动跳过该席本回合剩余动作直至 `end_turn`，下回合恢复正常决策；
  - 通过 `action_ack`（`status: "timeout_pass"`）通知 bot，迟到的过期回复会被裁判安全丢弃；若 bot 停止读取管道导致写缓冲阻塞超时，裁判按 `io` 错误终止对局。

### 3.1 options

每项有 `id`（`"a0"`、`"a1"`…，只在本次请求有效）和 `kind`。顺序就是 swb-core 枚举合法动作的顺序。

| `kind` | 附加字段 |
| --- | --- |
| `mulligan` | `replace`：要换掉的起手位置，空数组表示全留 |
| `play_card` | `source`（己方手牌位置）、`card_id`、`mode`（`"normal"` 或规则包真实模式 ID，如 `"enhance_5"`、`"accelerate_2"`、`"crystallize_2"`）、`mode_type`（`"normal"` / `"enhance"` / `"accelerate"` / `"crystallize"`）；特殊费用时附 `mode_cost` |
| `begin_fusion` | `source`（己方手牌融合主体位置）、`card_id` |
| `attack` | `source`（己方场上位置）、`target`（主战者或对方场上位置）、`card_id`（攻击者） |
| `evolve`、`super_evolve`、`activate_amulet` | `source`、`card_id` |
| `choose` | `choice_kind`（`board`、`hand`、`graveyard`、`mode`、`fusion`、`confirm`、`generic`）、`index`（原始候选次序）、`count`（候选总数）；指向已知对象时附 `target`；目标在场上、己方手牌或己方墓地时附 `card_id` 和 `label` |
| `use_extra_pp`、`end_turn` | 无 |

- 位置引用：`{"zone":"leader","seat":1}`、`{"zone":"board","seat":1,"slot":0}`、`{"zone":"hand","seat":0,"slot":3}`、`{"zone":"graveyard","seat":0,"slot":12}`。`slot` 从 0 开始，只在本次请求有效。
- `a112`（可选）：该动作在 swb-core `action-112-v2` 编码下的下标，方便用 swb-core 掩码训练的模型直接对齐。需要翻页的墓地选项没有此字段。
- 墓地选择不分页：超过 16 张时由裁判透明翻页展开并一次列出，每项带真实 `card_id` 和 `target`。
- 指向对方手牌或对方墓地的 `choose` 选项不带 `label` 与 `card_id`，`target` 只给位置。

## 4. 双轨可见状态（快照 + 公开事件流）

### 4.1 view

| 字段 | 含义 |
| --- | --- |
| `turn`、`first_seat` | 当前回合与先手席 |
| `players` | 按席排列的公开信息，见 §4.2 |
| `hand` | 本席手牌，每项 `slot`、`card_id`、`cost`（当前费用）、`spellboost`、`ub_bonus`、`fusion_used`、`public_known`（对手是否已知晓这张手牌的身份） |
| `deck` | 本席剩余牌库的多重集（按卡牌 ID 排序，不含顺序） |
| `deck_list` | 本席初始牌组（排序） |
| `graveyard` | 本席墓地卡牌 ID |

### 4.2 players[]

`seat`、`class_id`、`defense`、`max_defense`、`pp`、`max_pp`、`ep`、`sep`、`extra_pp_available`、`extra_pp_uses`、`turns_started`、`evolved_this_turn`、`super_evolved_this_turn`、`cards_played_this_turn`、`shadows`、`hand_count`、`known_hand`（`[{"slot", "card_id"}]`，该席手牌中**双方公开可见**的卡，如场上回手或公开卡效生成的卡）、`deck_count`、`graveyard_count`、`played`（打出过的卡）、`entered`（本局进场过的随从）、`emblems`（`id`、`countdown`）、`board`。

`board` 按场上位置排列：
- 随从：`kind:"follower"`、`card_id`、`attack`、`defense`、`max_defense`、`can_attack`、`leader_attack`、`attacked`、`summoned_this_turn`、`evolved`、`super_evolved`、`keywords`、`keywords_removed`、`barrier`、`ambush`。
- 护符：`kind:"amulet"`、`card_id`、`countdown`、`activated`。

### 4.3 history（动作历史）

每项 `{"turn", "seat", "action"}`，按发生顺序。`seat` 是自己时，`action` 与当时的选项相同（去掉 `id`、`a112`）。`seat` 是对方时只给公开部分：

| 对方动作 | 收到的内容 |
| --- | --- |
| `mulligan` | `{"kind":"mulligan"}`，不给换了哪几张 |
| `begin_fusion` | `{"kind":"begin_fusion"}`，不给手牌位置与融合主体 |
| `play_card` | `kind`、`mode`、`mode_type`、`card_id`（可选 `mode_cost`），不给手牌位置 |
| `attack`、`evolve`、`super_evolve`、`activate_amulet`、`end_turn`、`use_extra_pp` | 与选项相同 |
| `choose` | `kind`、`choice_kind`；目标在场上或是主战者时附 `target`；不给 `index`、`label`、`card_id` |

### 4.4 events（白名单公开事件流）

每项包含 `seq`（全局单调递增事件序号）、`turn`、`kind`、`seat`，以及按事件类型与接收视角投影的可选字段（`card_id`、`target_seat`、`target_zone`、`target_card_id`、`amount`、`mode`、`cause`）。采用**严格白名单制**（`PUBLIC_EVENT_KINDS`），未列入白名单的引擎内部事件不下发。

| 事件类别 | `kind` | 可见性规则 |
| --- | --- | --- |
| 回合与终局 | `turn_started`、`turn_ended`、`extra_pp_used`、`game_ended` | 双方完全公开（`game_ended` 的 `target_seat` 为胜者） |
| 抽牌与爆牌 | `card_drawn`、`card_burned`（`cause`: `overdraw` / `hand_full`） | 仅当事席可见 `card_id`，对方只见事件发生与原因 |
| 手牌变动 | `card_added_to_hand`、`card_returned_to_hand`、`card_discarded`、`card_fused` | 公开回手/公开加牌/弃牌双方可见 `card_id`；`revealed=false` 的复制加牌与 `card_fused` 对方不给 `card_id`（`card_fused` 公开融合材料张数 `amount`） |
| 出牌与进场 | `card_played`、`follower_summoned`、`amulet_entered`、`spell_resolved`、`amulet_activated` | 双方公开 `card_id`（附 `mode`/`cause`） |
| 进化与战斗 | `follower_evolved`、`follower_super_evolved`、`attack_declared`、`damage_applied`、`barrier_consumed`、`leader_healed`、`drain_healed` | 双方公开 `card_id`、`target_*`、`amount`、`cause` |
| 离场 | `follower_destroyed`、`amulet_destroyed`、`card_banished` | 场上随从/护符离场双方公开 `card_id` 与 `cause`；从牌库/手牌/墓地除外（如 `from_zone="deck"`）的 `card_banished` 仅当事席可见 `card_id`，对方只见事件发生与原因 |

`end_game` 会附带最后一段 `history` 与 `events`。

### 4.5 不下发的信息

对方未知手牌的身份、费用和来源；对方初始牌组；双方牌库顺序；随机种子（赛后公开）；对方的合法动作和选项内容；swb-core 的实体 ID、内部选项 ID 和原始事件元数据；对方墓地内容（只给数量，见 §7）。

## 5. 失败与结束

`end_game` 字段：`match_id`、`status`、`winner`、`history`、`events`，单局模式直接附 `seed`，多局赛程中为防对手凭种子推算后续局牌序，设 `seed_deferred: true` 并在赛程结束的 `shutdown.seeds` 中统一公开（即便中途某局出错，该已开局场次的种子也会随 `shutdown.seeds` 公开以便幸存方核对 `seed_sha256` 承诺）；失败时另有 `error_seat`、`error_code`。

多局交换先后手（`swap_seats`）**默认每局独立随机种子**（互换席位但固定各席牌组，兼顾卡组与先后手公平且零牌序泄漏）。仅在互相信任的离线自测基准中可显式开启 `--duplicate-seeds`（同牌复式：同组两局复用同一种子降方差）；**严禁在公开或互不信任的对战中开启 `--duplicate-seeds`**，否则常驻 bot 可记住第一局牌序从而完全获知第二局对手的起手与抽牌顺序。

| `status` | `winner` |
| --- | --- |
| `finished` | 胜者席号（平局为 `null`） |
| `truncated` | `null`（swb-core 默认 200 回合或 2000 步截断） |
| `bot_error` | `null` |
| `engine_error` | `null`，裁判或规则引擎出错，不计入成绩 |

`error_code`：`io`、`timeout`、`invalid_frame`、`incompatible`、`invalid_reply`、`illegal_action`。

## 6. 战报与复算

战报包含规则标识、双方牌组、先手、种子、`action-112-v2` 动作序列（含墓地翻页步）、结果、终局状态指纹 SHA-256、以及延迟分位数（p50/p95/max）。单局战报与多局赛程战报均可复算：

```powershell
python -B swbai_referee.py --verify trace.json
```

## 7. 当前已知局限

- **对方墓地内容与对方换牌张数未公开。** 真实客户端中对方墓地内容及换牌张数是否完全可见尚未逐项核实，0.3 保守维持隐藏以保证零泄漏。
- **爆牌（overdraw）对对方不公开卡牌 ID。** 同样为保持隐藏牌库不变性而保守处理，待对照实机客户端确认后再决定是否对对方公开。
- **换牌按先后手依次进行。** 消息内容与先手方选择完全独立（有测试），但后手方收到请求的时刻晚于先手方回复。
- **规则合法性以 swb-core 为准。** 协议保证同规则对战、严格信息隔离与可复算，不保证所有单卡规则与官方客户端 100% 同步。
- **无内置容器沙箱。** 参考裁判与本地 WebSocket 服务端不限制 bot 的网络/CPU/内存访问；公开在线擂台部署需外加容器隔离与网关 TLS（`wss://`）。

## 8. 与 0.2 的差异

- **联调 `swb-core` 补齐 4 项底层短板**：
  1. `HandCard.public_known` 精确追踪公开手牌：回手与公开加牌在 `players[].known_hand` 与 `view.hand[].public_known` 中准确下发，未公开复制（`revealed=false`）严格保持隐藏；
  2. `describe_action` 输出真实出牌模式（`enhance`/`accelerate`/`crystallize`、`mode_cost`）与独立 `begin_fusion`；
  3. 墓地选择选项补齐 `card_id` 与 `target: {"zone":"graveyard", ...}`，并新增 >16 张墓地翻页展开实测；
  4. 按需事件录制（默认关闭，对 RL 训练零开销）+ 白名单按席投影事件流 `events`。
- **对标 RiichiLab 升级对战架构**：
  1. 新增 WebSocket 传输与擂台服务端 `swbai_ws.py`（`/ws/play`、`/ws/validate`、`/ws/spectate`、Bearer Token 鉴权）及通用 Stdio↔WS 桥接器 `bots/ws_bridge.py`；
  2. 新增混合时间控制（`grace_ms` + `bank_ms` + 可选 `bank_refill_ms` + `on_timeout=forfeit|fallback`）与 `action_ack` 回执；
  3. 支持常驻多局会话（`hello`/`ready` 一次，`start_game`…`end_game` 多次，结束发 `shutdown`）与配对交换先后手评测（`--games N --swap-seats`）。
