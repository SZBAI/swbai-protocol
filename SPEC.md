# SWBAI 0.2 协议

SWBAI 是《影之诗：超凡世界》对战 AI 与裁判之间的协议。两个来源不同、语言不同的 bot 可以由同一个裁判主持对局。裁判以 [swb-core](https://github.com/SZBAI/swb-core) 为唯一规则实现：合法动作由它生成、卡效和随机过程由它执行、胜负由它判定。bot 只负责从裁判给出的选项里挑一个。

设计借鉴 MJAI 系擂台（[Gimite/mjai](https://github.com/gimite/mjai)、[mjai.app / RiichiLab](https://github.com/smly/mjai.app)）：标准输入输出、裁判驱动、请求绑定、分席可见性。

- 协议标识：`protocol = "swbai"`，`version = "0.2"`，`profile = "constructed-closed-v2"`（双人、闭牌组构筑）。
- 参考实现：[`swbai_referee.py`](swbai_referee.py)，一致性测试：[`tests/test_referee.py`](tests/test_referee.py)。

## 1. 传输

- 一局开两个 bot 进程，每个进程只收自己这一席的消息。裁判写 bot 的 `stdin`，读 bot 的 `stdout`。
- 每帧一个 UTF-8 JSON 对象，占一行，发送后立即刷新。接收端接受 LF 或 CRLF。单帧上限 65,536 字节（含行尾）。重复键、`NaN`/`Infinity`、非对象帧都视为格式错误。
- 调试输出写 `stderr`，裁判不读。
- 字段名和枚举值区分大小写。bot 应忽略不认识的字段，便于小版本增加字段。消息布局的破坏性变更会升协议版本。
- 同一席同一时刻最多一个待回复请求。

## 2. 会话

```
裁判 → bot   hello
bot  → 裁判  ready
裁判 → bot   start_game
裁判 → bot   request_action   （零或多次）
bot  → 裁判  action           （每个 request_action 恰好一条）
裁判 → bot   end_game
```

bot 只发送 `ready` 和 `action` 两种消息。

| 方向 | `type` | 字段 |
| --- | --- | --- |
| 裁判 → bot | `hello` | `protocol`、`version`、`profile` |
| bot → 裁判 | `ready` | 原样回显 `version`、`profile` |
| 裁判 → bot | `start_game` | 见 §2.1 |
| 裁判 → bot | `request_action` | 见 §3 |
| bot → 裁判 | `action` | `match_id`、`request_id`（整数）、`option_id`（本次 `options` 中某个 `id`） |
| 裁判 → bot | `end_game` | 见 §5 |

### 2.1 start_game

| 字段 | 含义 |
| --- | --- |
| `match_id` | 不透明字符串 |
| `seat` | 本席编号，`0` 或 `1`。之后所有 `seat` 都用这个编号 |
| `first_seat` | 先手席 |
| `classes` | 双方职业 ID，按席排列 |
| `own_deck` | 本席初始牌组，按卡牌 ID 排序，保留重复 |
| `ruleset_id` | `swb-core@<commit>` |
| `bundle_sha256`、`bundle_digest`、`card_catalog_sha256` | 规则包文件哈希、swb-core 计算的规则包摘要、卡表文件哈希。bot 可以加载同一份 swb-core 规则包做本地搜索 |
| `seed_sha256` | 种子承诺：`sha256("swbai-0.2:" + match_id + ":" + seed)` 的十六进制。种子在 `end_game` 中公开 |

## 3. request_action

| 字段 | 含义 |
| --- | --- |
| `match_id`、`request_id` | `request_id` 每席从 1 开始递增 |
| `timeout_ms` | 本次回复预算，从裁判提交发送起计时 |
| `turn` | 双方共用的回合计数 |
| `active_seat` | 当前回合归属。效果触发的选择可能由另一席决策，收件人始终是本次的决策者 |
| `phase` | `mulligan`、`main` 或 `awaiting_choice` |
| `prompt` | 仅 `awaiting_choice` 时有：swb-core 给出的选择提示文字（中文，仅供阅读，不保证稳定） |
| `view` | 本席可见状态快照，见 §4 |
| `history` | 自本席上一次收到消息以来发生的动作，见 §4.3 |
| `options` | 合法动作，见 §3.1 |

### 3.1 options

每项有 `id`（`"a0"`、`"a1"`…，只在本次请求有效）和 `kind`。顺序就是 swb-core 枚举合法动作的顺序。

| `kind` | 附加字段 |
| --- | --- |
| `mulligan` | `replace`：要换掉的起手位置，空数组表示全留 |
| `play_card` | `source`（己方手牌位置）、`card_id`、`mode`：`normal`，或 `special:<k>` 表示该手牌的第 k 个特殊出牌方式（爆能强化、融合等，见 §7） |
| `attack` | `source`（己方场上位置）、`target`（主战者或对方场上位置）、`card_id`（攻击者） |
| `evolve`、`super_evolve`、`activate_amulet` | `source`、`card_id` |
| `choose` | `choice_kind`（`board`、`hand`、`graveyard`、`mode`、`fusion`、`confirm`、`generic`）、`index`（原始候选次序）、`count`（候选总数）；指向已知对象时附 `target`；`label` 为候选的可读文字 |
| `use_extra_pp`、`end_turn` | 无 |

- 位置引用：`{"zone":"leader","seat":1}`、`{"zone":"board","seat":1,"slot":0}`、`{"zone":"hand","seat":0,"slot":3}`。`slot` 从 0 开始，只在本次请求有效。
- `a112`（可选）：该动作在 swb-core `action-112-v2` 编码下的下标，方便用 swb-core 掩码训练的模型直接对齐。需要翻页的墓地选项没有此字段。它是便利字段，编码升级后会改名。
- 墓地选择不分页：所有候选一次列出。翻页只是 `action-112-v2` 的实现细节，由裁判代为执行。
- 指向对方手牌的 `choose` 选项不带 `label`，`target` 只给位置。

## 4. 可见状态

### 4.1 view

| 字段 | 含义 |
| --- | --- |
| `turn`、`first_seat` | |
| `players` | 按席排列的公开信息，见 §4.2 |
| `hand` | 本席手牌，每项 `slot`、`card_id`、`cost`（当前费用）、`spellboost`、`ub_bonus`、`fusion_used` |
| `deck` | 本席剩余牌库的多重集（按卡牌 ID 排序，不含顺序） |
| `deck_list` | 本席初始牌组（排序） |
| `graveyard` | 本席墓地卡牌 ID |

### 4.2 players[]

`seat`、`class_id`、`defense`、`max_defense`、`pp`、`max_pp`、`ep`、`sep`、`extra_pp_available`、`extra_pp_uses`、`turns_started`、`evolved_this_turn`、`super_evolved_this_turn`、`cards_played_this_turn`、`shadows`、`hand_count`、`deck_count`、`graveyard_count`、`played`（打出过的卡）、`entered`（本局进场过的随从）、`emblems`（`id`、`countdown`）、`board`。

`board` 按场上位置排列：

- 随从：`kind:"follower"`、`card_id`、`attack`、`defense`、`max_defense`、`can_attack`、`leader_attack`、`attacked`、`summoned_this_turn`、`evolved`、`super_evolved`、`keywords`、`keywords_removed`、`barrier`、`ambush`。
- 护符：`kind:"amulet"`、`card_id`、`countdown`、`activated`。

### 4.3 history

每项 `{"turn", "seat", "action"}`，按发生顺序。`seat` 是自己时，`action` 与当时的选项相同（去掉 `id`、`a112`）。`seat` 是对方时只给公开部分：

| 对方动作 | 收到的内容 |
| --- | --- |
| `mulligan` | `{"kind":"mulligan"}`，不给换了哪几张 |
| `play_card` | `kind`、`mode`、`card_id`（卡已打出，公开），不给手牌位置 |
| `attack`、`evolve`、`super_evolve`、`activate_amulet`、`end_turn`、`use_extra_pp` | 与选项相同 |
| `choose` | `kind`、`choice_kind`；目标在场上或是主战者时附 `target`；不给 `index`、`label` |

`end_game` 会带上最后一段 `history`。

### 4.4 不下发的信息

对方手牌的身份、费用和来源；对方初始牌组；双方牌库顺序；随机种子（赛后公开）；对方的合法动作和选项内容；swb-core 的实体 ID、内部选项 ID 和原始事件元数据；对方墓地的内容（只给数量，见 §7）。

## 5. 失败与结束

`end_game` 字段：`match_id`、`status`、`winner`、`seed`、`history`，失败时另有 `error_seat`、`error_code`。

| `status` | `winner` |
| --- | --- |
| `finished` | 胜者席号 |
| `truncated` | `null`。swb-core 默认在第 200 回合或 2000 步后截断 |
| `bot_error` | `null` |
| `engine_error` | `null`，裁判或规则引擎出错，不计入成绩 |

`error_code`：

| 代码 | 含义 |
| --- | --- |
| `io` | 进程无法启动、提前退出或管道断开 |
| `timeout` | 超出 `timeout_ms` |
| `invalid_frame` | 帧格式不合规 |
| `incompatible` | `ready` 的版本或档位与 `hello` 不符 |
| `invalid_reply` | 消息类型、`match_id` 或 `request_id` 与当前请求不符（含重放旧回复） |
| `illegal_action` | `option_id` 不在本次 `options` 中 |

任何失败都立即结束对局。裁判不会替失败方选择动作。赛事可以把 `bot_error` 计为出错方判负。出错的一方收不到 `end_game`。

## 6. 战报与复算

参考裁判输出的战报包含规则标识、双方牌组、先手、种子、`action-112-v2` 动作序列（含墓地翻页步）、结果和终局状态指纹的 SHA-256。任何人都可以用同一版本的 swb-core 复算：

```powershell
python -B swbai_referee.py --verify trace.json
```

对局中 bot 先拿到种子承诺，赛后拿到种子，可以自行核对裁判没有中途更换种子。

战报是上帝视角，包含双方完整牌组和种子，不要在对局进行中发给任何一方。

## 7. 0.2 的局限

- **对方手牌只给张数。** swb-core 判断「对方手牌中哪些卡是公开的」时，只看卡是否来自牌库，不看效果是否标记为未公开（`revealed=false`）。为避免把不该公开的卡发出去，0.2 一律不给对方手牌身份，即使真实客户端里可见（例如对方回手的随从、加入手牌的衍生卡）。
- **对方墓地只给数量。** 真实客户端里对方墓地内容是否可见尚未核实。
- **对方换牌张数不公开。** 同样未核实。
- **换牌按先后手依次进行。** 消息内容与先手方的选择无关（有测试），但后手方收到请求的时刻晚于先手方回复。
- **特殊出牌方式只有序号。** `special:<k>` 没有对应模式名（爆能强化、融合等）。需要区分时，可以用 `a112` 和本地 swb-core 自行解码。
- **墓地选项没有卡牌 ID**，只有 `label`。墓地分页展开逻辑在现有固定牌组的随机对局中从未出现，尚未经过实战测试。
- **没有事件流。** 伤害、破坏、抽牌等中间过程不下发，bot 只能通过前后快照和 `history` 推断。
- **规则合法性以 swb-core 为准。** swb-core 的规则还在逐卡对照客户端核验，协议保证的是「双方在同一规则下对战、信息隔离、可复算」，不保证规则与官方客户端完全一致。
- **参考裁判只做本机进程隔离。** 不限制 bot 的网络、CPU、内存和文件访问。公开擂台需要另外部署沙箱。
- **单次回复超时，没有回合时间池。**

## 8. 一致性测试

`tests/test_referee.py` 覆盖：

- **隐藏信息不变性**：对方从不出牌时，把对方整副牌组换成完全不同的卡，或者倒转顺序，本席收到的全部消息逐字节相同（4 组牌组 × 4 个种子 × 2 席 × 2 先手）。往投影里人为注入一处依赖对方手牌的字段，该测试 64 个用例全部失败。
- **换牌独立**：后手方的换牌请求与先手方换几张无关。
- **无内部字段**：随机对局中的所有消息不含实体 ID、内部选项 ID、种子（`end_game` 除外）等字段，对方动作不含换牌位置、选项序号和标签。
- **随机对局与复算**：40 局随机对局全部正常结束，每局都能复算，种子与承诺一致，`request_id` 连续，选项 ID 连续。
- **篡改检测**：改动种子后复算失败。
- **传输**：版本不匹配、重放旧请求、错误 `match_id`、非法选项、非 JSON 输出、超时、提前退出、帧规则，以及一局完整的跨进程对局。

## 9. 与 0.1 的差异

0.1（2026-11-29）的参考裁判基于 SWB-RL 的 Python 引擎，已随 SWB-RL 一起归档。0.2 的消息框架、请求绑定、失败分类与 0.1 相同，变化如下：

- 裁判改为 swb-core。`ruleset_id` 和哈希字段随之改变，档位升为 `constructed-closed-v2`。
- 新增 `history`（双方动作的公开部分）。
- `view.players` 增加 `extra_pp_uses`、`turns_started`、本回合进化标记、`cards_played_this_turn`、`graveyard_count`、`played`、`entered`、`emblems`，随从增加攻击可用性、屏障、潜伏等字段，护符增加 `activated`。
- `view` 增加本席 `deck`、`deck_list`、`graveyard`、`first_seat`、`turn`。
- 新增种子承诺 `seed_sha256` 和赛后公开的 `seed`。
- 选项增加 `card_id`、`a112`、`count`、`label`；墓地选择不再分页，删除 `choice_page`；`begin_fusion` 并入 `play_card` 的 `special:<k>`。
- `start_game` 增加 `classes`。

## 10. 后续方向

- 修正 swb-core 的公开手牌判定后，下发对方手牌中的公开卡。
- 公开事件流（白名单制：新事件类型默认不下发）。
- 特殊出牌方式的模式名、墓地选项的卡牌 ID。
- 回合时间池；对局中途的观战视图。
- 擂台沙箱：每个 bot 独立容器、禁网、资源配额。
