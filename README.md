# SWBAI

《影之诗：超凡世界》AI 对战协议。不同来源、不同语言的 bot 可以由同一个裁判主持对局。裁判使用 [swb-core](https://github.com/SZBAI/swb-core)：合法动作、卡效、随机过程和胜负都由它决定，bot 只从裁判列出的选项里挑一个，并且只收到自己这一席可见的信息。

当前版本 **0.2**。完整规范见 [SPEC.md](SPEC.md)。

## 一局是怎样的

```
裁判 → {"type":"hello","protocol":"swbai","version":"0.2","profile":"constructed-closed-v2"}
bot  → {"type":"ready","version":"0.2","profile":"constructed-closed-v2"}
裁判 → {"type":"start_game","match_id":"…","seat":0,"first_seat":1,"own_deck":[…],"seed_sha256":"…",…}
裁判 → {"type":"request_action","request_id":1,"phase":"mulligan","view":{…},"history":[],
        "options":[{"id":"a0","kind":"mulligan","replace":[]},{"id":"a1","kind":"mulligan","replace":[0]},…]}
bot  → {"type":"action","match_id":"…","request_id":1,"option_id":"a1"}
…
裁判 → {"type":"end_game","status":"finished","winner":0,"seed":…,"history":[…]}
```

每行一个 JSON 对象，经由 bot 进程的 stdin/stdout 传输。bot 用什么语言写都可以。

## 运行

需要 Python 3.12，以及已构建好 Python 模块的 swb-core（构建方法见 swb-core 的 README）。

```powershell
git clone https://github.com/SZBAI/swb-core
git clone https://github.com/SZBAI/swbai-protocol
cd swbai-protocol
$env:SWB_CORE = "..\swb-core"
```

两个示例 bot 对战，保存战报并复算：

```powershell
python -B swbai_referee.py --seed 7 --output trace.json
python -B swbai_referee.py --verify trace.json
```

接入自己的 bot，用 JSON 数组给出命令行：

```powershell
python -B swbai_referee.py --bot-0 '["python","my_bot.py"]' --bot-1 '["node","bots/rule_bot.mjs"]' --deck-0 2 --deck-1 5
```

`--deck-0`/`--deck-1` 是 swb-core `data/decks/fixtures.json` 中固定牌组的序号。不给 `--seed` 时，裁判生成一个随机种子，赛前只公开它的哈希，赛后再公开种子本身。

运行一致性测试：

```powershell
python -B -m unittest discover -s tests -v
```

## 文件

| 文件 | 内容 |
| --- | --- |
| [SPEC.md](SPEC.md) | 协议规范 |
| [swbai_referee.py](swbai_referee.py) | 参考裁判：信息投影、stdio 传输、对局循环、战报复算 |
| [bots/random_bot.py](bots/random_bot.py) | 随机选择合法动作的 Python bot |
| [bots/rule_bot.mjs](bots/rule_bot.mjs) | 简单规则 Node.js bot |
| [tests/test_referee.py](tests/test_referee.py) | 一致性测试 |

## 防作弊设计

- **只能选，不能编。** bot 回复的只是本次请求里的一个选项 ID，并且必须同时回显 `match_id` 和当前 `request_id`。格式错误、重放旧回复、选项越界、超时、进程退出，都会立即结束对局并报告是哪一席、哪一类错误。
- **按席投影。** 对方手牌（只给张数）、牌库顺序、对方的合法动作、swb-core 内部 ID 和随机种子都不下发。对方的动作只给公开部分，例如对方换牌只会知道「对方换过牌」，不会知道换了哪几张。
- **用测试证明不泄漏。** 让对方从不出牌，然后把对方整副牌组换成完全不同的卡或打乱顺序，本席收到的消息必须逐字节相同。往投影里人为注入一处依赖对方手牌的字段，这项测试会全部失败。
- **可复算。** 种子先承诺后公开，战报记录完整动作序列，任何人都能用同版本 swb-core 重放并核对终局状态指纹。

## 现行版本的局限

0.2 是第一个可用版本，下面这些问题已知，后续版本会逐步解决：

- **对方手牌只给张数。** swb-core 判断对方手牌是否公开的逻辑不够严格，为了不泄漏，0.2 一律隐藏对方手牌的身份，即使真实客户端里可以看到（例如对方回手的随从）。
- **对方墓地只给数量，对方换牌张数不公开。** 这两项在真实客户端里是否可见，还没有核实。
- **没有事件流。** 伤害、破坏、抽牌等中间过程不下发，只有每次决策时的完整快照，以及双方动作的公开记录。
- **特殊出牌方式只有序号**（`special:0`），没有爆能强化、融合等模式名。**墓地选项没有卡牌 ID**，而且墓地分页展开在现有固定牌组的测试中从未出现，尚未经过实战测试。
- **只有单次回复超时**，没有回合时间池。
- **规则以 swb-core 为准。** swb-core 的规则还在逐卡对照客户端核验，部分卡效可能与官方客户端不同。每局都会记录规则版本和哈希，结果只在该版本规则下有效。
- **参考裁判没有沙箱。** 它在本机直接启动 bot 进程，不限制网络、CPU、内存和文件访问，只适合运行你信任的 bot。公开擂台需要另外部署隔离环境。
- **只提供 stdio 传输**，没有远程（WebSocket）接入。

发现新问题请提 issue，协议会按问题迭代。

## 来历

0.1 版（2026-11-29）基于 SWB-RL 的 Python 引擎实现，验证过两个独立 bot 的跨进程对战和复算。0.2 改用 swb-core 作为裁判，增加了动作历史、种子承诺和更完整的可见状态。差异见 [SPEC.md §9](SPEC.md#9-与-01-的差异)。协议设计借鉴了日麻 AI 的 [mjai](https://github.com/gimite/mjai) 协议和 [mjai.app / RiichiLab](https://github.com/smly/mjai.app) 擂台。

## 许可证

MIT，见 [LICENSE](LICENSE)。卡牌名称和游戏内容的相关权利归原权利人所有。
