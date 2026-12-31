# 架构

这份文档写规则、数据格式和取舍，给要改代码或核对说法的人看。安装和使用见 [README](../README.md)。

- [一圈主循环](#一圈主循环)、[模块](#模块)、[状态机](#状态机)
- 规则：[秤](#秤)、[称粉锁定](#称粉锁定)、[FrameGate](#framegate哪些画面送给模型)、[CoachFusionGuard](#coachfusionguard什么时候开口)、[分数和下一杯](#分数和下一杯)、[冲煮记忆](#冲煮记忆)
- 接口：[模型层](#模型层)、[HUD](#hud)、[审计记录](#审计记录)、[网页控制台](#网页控制台)、[同步](#同步)、[O5 Harness 和 Skill](#o5-harness-和-skill)
- 依据：[上板保护](#上板保护)、[评测](#评测)、[资料核对](#资料核对)、[没有做的](#没有做的)、[来源](#来源)

## 一圈主循环

`session.run_live` 每圈做五件事，最多等秤 50 毫秒：

1. 取走秤的全部新读数。蓝牙线程收到时就打上时间戳，主循环慢了也不会错位。
2. 取摄像头最新的一张。`FramePump` 每 0.5 秒拍一张，只留最新的。
3. 处理触摸、麦克风、键盘。
4. 调用 `CoachEngine.tick(now)`：收回模型的回答，推进当前阶段，返回现在可以说的提示。
5. 提示交给扬声器。屏幕内容变了才重画，每秒最多 10 次，画图时间不超过一半。

每次模型调用都在自己的线程里，主循环从不等它。模型慢或者断了，秤和计时照常提醒。

`CoachEngine` 不碰设备，不开线程，时间全由调用者传入。所以回放（`session.run_replay`）用的是同一个引擎，只是时钟和模型耗时换成模拟的。同一份记录每次得到同样的提示和审计。

## 模块

| 文件 | 负责 |
|---|---|
| `models.py` | 各模块之间传的数据类型。时间用整数毫秒，重量用整数厘克 |
| `recipe.py` | 读网站配方里的文字步骤，生成默认配方，按语音改配方（有上下限） |
| `engine/coach.py` | 五阶段状态机 |
| `engine/dose.py` | 称粉锁定 |
| `engine/brew.py` | 跟踪一杯：重量、流速、当前是哪一段、什么时候算冲完 |
| `engine/gate.py` | FrameGate：哪些画面值得送给模型 |
| `engine/fusion.py` | CoachFusionGuard：证据够不够，现在能不能开口 |
| `engine/review.py` | 三项分数和下一杯建议 |
| `engine/jobs.py` | 模型调用：实时用线程，回放用模拟时钟 |
| `hal/scale.py` | BOOKOO 编解码和三种来源 |
| `hal/camera.py` | MaixPy、OpenCV、回放、合成画面，以及 `FramePump` |
| `hal/audio.py` | 扬声器、麦克风、半双工、唤醒词 |
| `hal/display.py`、`hal/pixels.py` | 640×480 HUD 的排版和绘制 |
| `hal/board.py` | 占用标记、退出信号、触摸、按键 |
| `providers/` | MiniCPM 接口、实时语音、离线规则、回复解析 |
| `net.py` | HTTPS 证书，所有联网代码都经过这里。带 Key 的请求和写入请求还不跟随跳转 |
| `harness.py` | Skill 和 O5 Harness 共用的工具，以及本机 HTTP 服务 |
| `store.py` | 冲煮记忆：本机 SQLite，按豆子找出上一杯和最好的一杯 |
| `web_server.py`、`web/index.html` | 网页控制台：JSON 接口、SSE、沙盒 |
| `evidence.py` | 从审计记录里算出每次模型调用看到了什么、改变了哪一句 |
| `submission.py` | S2 投稿文字，数字都取自示例和评测结果，导出前去掉 Key 和个人信息 |
| `sync.py` | 吧台笔记同步 |

## 状态机

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> BEAN_SCAN: 长按，或没有豆子时点一下
    IDLE --> PREP_DOSE: 点一下，或秤锁定了粉量
    BEAN_SCAN --> PREP_DOSE: 认出来了，或试满 6 次
    PREP_DOSE --> BREWING: 秤开始计时，或锁定后点一下
    BREWING --> PREP_DOSE: 刚开始就停表
    BREWING --> POST_BREW_REVIEW: 停表、提起滤杯、超时
    POST_BREW_REVIEW --> IDLE: 点一下，或满 3 分钟
```

图里没画的规则：

- **秤的计时器说了算。** 不管停在哪个阶段，秤一开始计时就进入 `BREWING`。如果上一杯还在复盘，先存好它的记录。
- **取消**回到 `IDLE`。冲煮中取消时，已经冲了 20 秒或注了 60 克以上的，照样留下审计记录。
- **刚开始就停表**指不到 20 秒并且不到 60 克。粉量保留，回到称粉。
- **冲完**有五种信号：停表事件、计时归零、计时停住 2.5 秒、提起滤杯、超过目标时间 2 分钟。也可以长按屏幕结束。用语音说“下一步”只在水注完之后有效，免得听错一个词就结束了。
- **提起滤杯**指重量比最高值少 50 克以上并持续 1.2 秒。水还没注完时要持续 8 秒，因为中途提起来晃一下很常见。
- `PREP_DOSE` 10 分钟没动静就回到 `IDLE`。

出了问题怎么退：

| 问题 | 教练怎么做 |
|---|---|
| 秤 3.5 秒没有读数 | 说一次“秤断开了，先按时间走”，用自己的时钟按配方报段。恢复后自动接上 |
| 画面 5 秒看不清，或视觉模型一直失败 | 说一次“看不清粉床，先按秤走” |
| 豆袋 6 次没认出来 | 用默认配方 |
| 粉床 3 次没看清 | 只按秤复盘 |
| 语音没听懂 | 先用 1B 模型看画面和读数，说现在该做什么。再不行就请对方再说一次 |

## 秤

### 20 字节的帧

每帧 20 字节，第 0 字节是 `0x03`，全部 20 字节异或等于 0。整数都是大端。

| 类型 `b[1]` | 字段 |
|---|---|
| `0x0B` 重量 | 计时毫秒 `b[2:5]`；单位 `b[5]` 是 1 或 2；重量厘克 `b[6]` 符号 + `b[7:10]`；流速厘克每秒 `b[10]` 符号 + `b[11:13]`；电量 `b[13]`，不超过 100 |
| `0x0D` 事件 | 事件号 `b[2]`，不超过 4（0 停止，1 开始）；计时 `b[3:6]`；可选的重量 `b[6:10]` 和结果 `b[10:13]` |
| `0x0F` 粉量 | 可选的粉量厘克 `b[2:6]` |

符号字节是 `+` 或 `-` 的 ASCII。校验不对的丢掉。校验对但类型不认识、字段超范围的，保留成 `unknown`，不影响后面的帧：固件升级可能带来新的帧，悄悄丢掉就没人知道。

### 三种来源

| 参数 | 名字 | 怎么来 | 能发命令 |
|---|---|---|---|
| `--scale ble` | `ble_direct` | bleak 连 `BOOKOO_SC_U…`，服务 `0x0FFE`，订阅 `0xFF11`。断了自己重连 | 能 |
| `--scale poll` | `shared_pour_poll` | 每秒 GET 一次吧台状态接口。失败时逐步放慢，最长 15 秒一次 | 不能 |
| `--scale replay:文件` | `replay` | JSONL 记录 | 不能 |

状态接口里的 `latest` 在秤关机后会留很多天，所以超过 30 秒就当作没有读数。接口里还有客人的名字和留言，解析时只取需要的字段，其余丢掉。

### 两条命令

停止计时 `03 0A 05 00 00 0C`，去皮 `03 0A 01 00 00 08`，写到 `0xFF12`。

- 默认 dry-run，只打印本来要发什么。
- 只发一次，不排队也不重试。断线重连之后才到的去皮会毁掉一杯。
- 冲完以“提起滤杯”结束时自动停表。命令在自己的线程里发，不挡住主循环。
- 厂家协议写明，停表只在计时和粉水比模式下有效。

## 称粉锁定

规则和 shared-pour 服务器相同：

- 先归零（正负 1.5 克以内），之后才开始找。
- 5 到 45 克之间，1.2 秒内起伏不超过 0.4 克，流速不超过每秒 1 克，就锁定。
- 超过 55 克说明放的是壶或者在冲滤纸：撤销刚才的锁定，恢复之前的粉量。
- 秤自己发来的粉量帧（`0x0F`）在 5 到 45 克之间就直接采用。15 分钟没用就过期。

锁定后按原配方的比例换算水量，并把两个数都说出来：“粉 15.2 克，水 243 克”。锁错了，对方马上听得出来。粉量不到配方的 0.6 倍或超过 1.6 倍时，前面加一句“确认一下”。

## FrameGate：哪些画面送给模型

每张图先缩成 32×24 的灰度图。太暗或一片均匀的不送，上一次调用没回来也不送。其余按下面的理由决定，从上往下，先满足哪条算哪条：

| 理由 | 条件 | 距上次至少 |
|---|---|---|
| `confirm` | 上一张看出了问题，或者水快滴完了，需要第二张 | 0.8 秒 |
| `anomaly` | 流速到了每秒 7 克，或注过了头 | 2 秒 |
| `boundary` | 下一段还有不到 4.5 秒，或正在推迟 | 1.5 秒 |
| `motion` | 和上次送出的画面差别大 | 3 秒 |
| `cadence` | 没有特别的事，定期看一眼 | 8 秒 |

一杯最多 60 次。满了以后只放行前三种。

## CoachFusionGuard：什么时候开口

分成两个问题：证据够不够，现在能不能说。

### 证据

MiniCPM-V 的判断要过这几关：

1. 图拍了超过 4 秒，不用。那一刻已经过去了。
2. 蒸汽、手或壶挡住粉床，太暗，或者置信度低于 0.6，不用。
3. 秤不同意，不用。没在注水，就不会有“水冲到滤纸”。
4. 要连续两张图都看到，间隔不超过 7 秒。

例外只有粉床冲出坑：这时流速如果到了每秒 7 克，一张就够，因为秤是第二个证人。

置信度是模型自己报的，所以两个来源说法一致，比一个很高的分数更可信。看冲煮画面的提示词里也不写重量和流速，免得它顺着数字猜。

### 说话

每句提示都有自己的优先级、冷却时间、每杯次数上限和有效期，写在 `fusion.POLICIES`。例如“水流偏外，收回中心”：冷却 15 秒，一杯最多 3 次，等 4 秒还没轮到就作废。

- 两句之间至少隔 3.5 秒，长句子按字数再加。
- 下一段快到时，不重要的话先让路，不会盖住报段。
- “停，水多了”、对提问的回答、对口令的回应可以插队。
- 没说出口的也记进审计的 `suppressed`，写明原因。

### 推迟注水

到了该注下一段的时候，如果 5 秒内的一张可信画面显示液面还高，教练就说“液面还高，先等等”，把这一段往后推，最多 12 秒。液面降下来立刻报段。后面各段跟着顺延。

这是模型输出改变后续动作最直接的一处：只有秤的话，计时到了就会叫人注水。

## 分数和下一杯

闷蒸、稳流、收尾各从 5 分开始，每扣一分都写明原因，规则在 `engine/review.py`：

| 项 | 扣分的原因 |
|---|---|
| 闷蒸 | 闷蒸水和计划差 20% 以上（无计划目标时按粉量 1.6 到 3.3 倍）；停顿和计划差 8 秒以上；有干粉 |
| 稳流 | 平均流速不在每秒 3 到 6 克之间；有几段超过每秒 8 克；忽大忽小；水冲到滤纸；冲出坑 |
| 收尾 | 总水量差 5% 以上；用时差 15% 以上；细粉堵塞；粉床不平；挂壁多 |

下一杯最多改一处研磨（或水温）、一处注水。改多了，就不知道是哪一处起了作用。研磨先听口感，再看粉床有没有堵，最后看用时。

这套分数是写死的规则，和 shared-pour 网页上 AI 点评的分数不是一回事。

## 冲煮记忆

`BrewStore` 把每杯存成 `runs/coach.sqlite3` 里的一行：豆子、配方、实测、推迟了多久、画面问题、粉床、口感、三项分数、下一杯建议。没有照片和录音。口感那一栏含冲煮者的原话，这个文件不进 git，也不上传。

- **什么时候写**：一有口感就写，离开复盘时补全同一行。点过口感之后断电，这一杯也还在。没说口感的杯子在离开复盘时才写。
- **怎么认出同一支豆子**：豆名去掉空格、标点和大小写之后一个包含另一个，并且处理法不冲突。豆袋和吧台笔记的写法很少完全一样。
- **说什么**：`brief_for_bean` 返回上一杯、最好的一杯和一句不超过 16 个字的话。认出豆袋和进入称粉时说这一句。它只是建议，不会自动改配方，因为研磨在教练手够不到的地方。
- **不影响可重复**：回放、评测和沙盒用内存里的库，引擎默认没有库，所以同一份记录仍然得到同样的结果。
- **坏了怎么办**：`BrewStore` 不抛数据库错误。打不开文件就改用内存，写不进去就跳过，原因打印在终端里。
- **Harness 的口感**：`save_taste_feedback` 记到 30 分钟内的最新一杯。那一杯没有记录过时，按当前豆子的配方单独记一条。

## 模型层

所有角色在 `providers/__init__.py` 里共用一个接口。`minicpm_openai.py` 接 MAP 或任何 OpenAI 兼容服务，`offline.py` 是离线替身。

| 角色 | 输入 | 要求模型返回 |
|---|---|---|
| `ocr` | 豆袋照片 | `name` `origin` `process` `variety` `roast_date` `notes` `confidence` |
| `vision` | 冲煮画面、第几秒 | `view` `pour` `slurry` `bloom` `channeling` `confidence` `note` |
| `bed` | 粉床画面、总水量、用时 | `flatness` `wall` `fines` `grind` `pour_fix` `confidence` |
| `omni` | 语音、画面、秤读数 | 一句话，或调用工具 `coach_action` |
| `router` | 一句文字 | `action` `value`；或口感 `taste` `sensory` |
| `tts` | 一句文字、语气 | WAV |

**模型的输出不可信。** `parse.py` 只认事先列好的词，不认识的词变成“没看到”，超出范围的数字作废。改配方时，模型只能提议，上下限由 `recipe.adjust` 决定：水量 60 到 800 克，段数 1 到 12，水温 80 到 100 度，粉量 5 到 45 克。日期有歧义（`03/04/2026`）就留空。

**失败时**：每个角色有自己的时限。返回 402 或 429 之后，这个模型停用 30 秒。联网请求不跟随跳转，免得把 Key 送到别的主机。错误信息里的 Key 会换成 `***`。

### 说话

`POST /v1/audio/speech` 返回的是 SSE 分片，不是一个音频文件。`speech_from` 按顺序拼接 `speech.audio.delta`，等到 `speech.audio.done` 才算完整；中途断了就不用，不播半句话。流式 WAV 头里的长度是占位的 `0xFFFFFFFF`，`repair_wav` 改成真实长度，否则 `aplay` 和 `wave` 都会出错。

语气写在文字前的括号里：平时“沉稳温和”，提醒时“温和提醒”，叫停时“急促有力”。

固定的句子在启动时合成一次，存成 WAV，冲煮时直接播，不等网络。临时的句子现合成，4 秒没回来就退到 macOS 的 `say`，再退到提示音。“停，水多了”从不等合成。

### 实时语音

`realtime.py` 用标准库实现 WebSocket，接 `minicpm-o5-realtime`：

1. 连接后等 `session.queue_done`，再发 `session.init`，等 `session.created`。
2. 每秒发一个单元：16 kHz 的 float32 声音，没说话也发静音。带画面时每个单元正好一张 JPEG。
3. 对方边说边发，不等说完。模型回一句话，或者调用 `coach_action`（改水量、开始、取消、口感等）。
4. 连接、握手、每个单元都是 1 秒没动静就放弃，改问 `MiniCPM-V-4.7-1B`，再用自己的扬声器播。

教练只要文字回复，不用模型自己的声音。这样播放只有一个出口，半双工才管得住。要边说边听、随时打断，用官方的 [O5 Harness](#o5-harness-和-skill)。

官方协议页面是网页控制台里的应用，抓不到文字。这里的字段来自官方笔记和两个连过真实服务的开源项目，只对过模拟服务器。

### 离线替身

`offline.py` 用颜色规则分析合成画面的真实像素，所以雾和遮挡确实会影响它。它看不懂真实照片，遇到就报置信度 0。豆袋文字是跟着合成画面一起给的，没有做字形识别。它只用来检验流程。

## 上板保护

| 保护 | 做法 | 代码 | 测试 |
|---|---|---|---|
| 证书 | 存在 `/etc/ssl/certs/ca-certificates.crt` 就明确使用它，HTTPS 和 WSS 都经过同一个函数 | `net.tls_context` | `test_hud.py` |
| 防 OTA 打断 | 运行期间把进程号写进 `/maixapp/modelbest/run/busy`。退出、出错、SIGINT、SIGTERM、SIGHUP 都会删掉。别的进程正占用时拒绝启动。不碰 `modelbest/` 下的其他文件 | `board.BusyLock` | `test_board.py` |
| 摄像头 | 一个进程只有一个 `FramePump`，由同一个线程打开、读取、关闭，只关一次 | `camera.FramePump`、`MaixCamera` | `test_camera.py` |
| 半双工 | 播放和录音抢同一把锁，播放时一定不录音。急的话可以打断录音 | `audio.HalfDuplex` | `test_audio.py` |
| 内存和刷新 | 屏幕每秒最多画 10 次，内容没变就不画。只留最新一帧。历史记录有长度上限 | `session._Screen` | `test_live.py` |

录音默认用 MaixPy 的 `audio.Recorder`。设了 `SHARED_POUR_MIC` 就改用 `arecord -D <设备> -r 16000 -c 1 -f S16_LE`。播放用 `aplay -D plughw:0,1`。

内存只在开发机上量过：Linux x86_64、Pillow 字体、示例的一杯按真实时间跑完，开着冲煮记忆和网页控制台，峰值 69 MB。板上要按 README 第 7 步再量。

## HUD

屏幕只有 49×37 毫米，要在一臂之外看清，所以每屏只有一个大数字，最小的字 24 像素，最下面一条留给提示。颜色分三种：绿色是信息，橙色是提醒，红色是停。

**触摸**：按钮由 `touch_buttons(phase)` 给出，画的和判断点中的是同一份坐标，所以看到哪里就能点哪里。`board.resolve_touch` 先找按钮，没点中再按原来的 `gesture` 处理。冲煮时没有按钮，水溅到屏幕不会改变这一杯。

**视觉标记**：冲煮界面顶部的标记由引擎算出。12 秒内有一张可信的画面才写“视觉正常”。教练因为画面开口或推迟注水时，写“冲壁纠偏”“高液面停”等。其他时候写“仅按秤走”。下面一行写模型名和它让教练做了什么。

`display.layout()` 只产生一份绘图清单，再由不同的后端画：标准库栅格（PPM、PNG）、SVG、HTML、Pillow。板上用 MaixPy 的 `display`，字体用 `/maixapp/share/font/SourceHanSansCN-Regular.otf`。没有 Pillow 或字体时用自带的 16 像素点阵字，覆盖 GB2312 的全部汉字和带重音的拉丁字母。

## 审计记录

每冲完一杯存一份 JSON，格式名 `shared-pour-coach/audit@1`。里面没有照片、录音和 Key。

| 字段 | 内容 |
|---|---|
| `bean` `recipe` `dose` | 豆子、最后用的配方、粉量和它的来源 |
| `brew` | 怎么结束的、计时、水量、滴完时间、推迟了多久、每次注水、每秒一个点的曲线 |
| `cues` | 每句提示：时间、内容、有没有说出口、当时的秤读数和画面判断 |
| `suppressed` | 没说出口的提示和原因 |
| `vision_gate` | 看了多少帧，因为什么送了多少帧 |
| `model_calls` | 每次调用的角色、模型、耗时、结果、错误、有没有被采用 |
| `voice` `taste` `bed` `visual_issues` | 听到的话、口感、粉床、确认过的画面问题 |
| `score` `next_cup` | 三项分数、扣分原因、下一杯怎么改 |

想知道教练为什么说某句话，找到那条 `cues`，再看它前面最近的一次 `model_calls`。`evidence.explain` 就是这样做的，控制台、演示页和投稿文字都用它。

## 网页控制台

`web_server.py` 用标准库的 `ThreadingHTTPServer`，默认监听 `127.0.0.1:8766`。页面是一个 HTML 文件，不引用外部资源。

| 地址 | 内容 |
|---|---|
| `GET /api/state` | 当前阶段、屏幕 SVG、秤读数、豆子和上一杯的结论、最近的模型调用、安全开关 |
| `GET /api/events` | 同样的内容，用 SSE 推送，变了才发 |
| `POST /api/action` | `scan` `start` `next` `cancel` `taste` `touch` `voice_text`，沙盒里还有 `run_demo_step` `reset_sandbox` |
| `GET /api/history` | 历史、每支豆子的分数、审计记录。加 `?audit=名字` 看一份 |
| `GET /api/export-submission` | 投稿文字 |

- **引擎只有一个主人。** 真实冲煮时，主循环每秒最多交出 5 次快照，网页的操作排进主循环的队列。没有人看页面时不生成快照。沙盒有自己的引擎和模拟时钟。
- **别的网站进不来。** `Host` 必须是本机名或 IP 地址，防止 DNS 重绑定。操作还要求 `Origin` 相同、正文是 JSON。页面的 CSP 只允许它自己的脚本。
- **没有登录。** 所以默认只听本机。控制台不能去皮和停表，也改不了安全开关。

## 同步

`sync.py` 把冲完的一杯写进 withkeya.com 的笔记。`--no-dry-run` 和 `SHARED_POUR_SYNC_WRITE=1` 两个都打开才会联网，否则只写进 `runs/outbox.jsonl`。服务器接受匿名写入，所以防误写只能靠这里。

- ESP32 已经记下的一杯：只补口感 `taste_feedback`。
- 网站没见过的一杯：新建，带 `analyze: false`，不触发付费分析。
- 只允许这两种地址，不重试，因为重试会变成两杯。
- 从不发送已有笔记的 `notes`（会盖掉别人写的字）和评论（会触发付费的 AI 回复）。

## O5 Harness 和 Skill

两者共用 `harness.py` 里的工具。参数先按 JSON Schema 检查，出错时返回一句能念出来的话，因为读它的是模型。

| 给谁 | 工具 | 怎么调 |
|---|---|---|
| O5 Harness | `get_scale_live` `tare_scale` `stop_timer` `get_active_bean_recipe` `save_taste_feedback` | POST `http://127.0.0.1:8765/<工具>` |
| Skill | `scan_bean` `coach_step` `review_bed` `ask_coach` `fetch_bar_status` | `python3 skill/cli.py <工具> --json '{…}'` |

- 服务只监听 127.0.0.1，并且拒绝浏览器发来的请求，免得本机打开的网页去控制秤。
- 秤还在计时的时候不去皮，免得听错一句话就丢了这杯的水量。
- `coach_step` 每次是一个新进程，加 `--session 文件` 才记得之前几步。画面上的问题要连续两次看到才提醒，返回里的 `look_again` 就是在要第二张图。
- `harness/o5_config.coffee.json` 是模板。`serve-tools --merge-config` 把它并进官方的完整配置，其他设置原样保留。
- Harness 里由 MiniCPM-o 5 自己看画面、自己决定说什么，不经过这里的状态机和 FusionGuard。

## 评测

`eval/benchmark.py` 把 57 个合成场景各跑两遍：对照组没有模型，只有秤和计时器；教练组有画面和语音。两边是同一个引擎。

- **场景**：`eval/scenarios.py` 里有一个照剧本注水的冲煮者、一台模拟的秤和一个会积水的滤杯。液面由注水和下水算出来，不是标注的。画面是 320×240 的真实像素。冲煮者不会因为提示而改变动作，所以这里检验的是“看没看出来”，不是“咖啡有没有变好”。
- **错误**：每个错误有名字、起止时间和“谁看得见”。提示在错误期间或结束后 5 秒内说出来才算指出。没有错误时说了，算误报。
- **两类错误分开算**：秤看得见的（注太快、注多了、注晚了、断线）两组应该一样好。只有画面看得见的，对照组本来就不可能指出，列出来是为了说明差在哪里，不是说它做得差。同样地，由语音指令改动当前配方的场景（如 `set_stages`、`set_water`，标记为 `voice_mutated`）里，对照组听不见语音，由此引发的配方漂移提示单列在 `voice_drift` 中而不计入对照组主表误报和 `faults()`，同时保留原始 `said` 记录供核对。
- **功能检查** 82 项：豆袋字段、问答、改配方、推迟注水、称粉换算与冲洗回滚、口感与冲突建议、粉床、评分、静默复盘、断网与遮挡退路、单杯调用上限，覆盖全部 31/31 条 `POLICIES`。
- **复现**：随机种子是固定的，也不读当前时间。Python 3.10 和 3.12 的结果逐字节相同。`tools/check_demo.py` 会重跑并对比。

这些数字**不能**说明：

- MiniCPM 认得准不准。代答的是一套针对合成画面写的规则，规则和场景是一起写的，分数高是应该的。
- 板子上跑得怎么样。模型耗时是模拟的：OCR 和视觉参考了社区在真板上的测量，其余是估计。
- 豆袋文字能不能认出来。这里只检验了从文字里取字段。

换成真实模型后，应该用自己拍的画面重新标注、重新评测：把照片放在记录旁边，用 `{"t": 毫秒, "frame": {"file": "照片.jpg"}}` 写进 JSONL，再运行 `replay 文件 --provider map --audit 结果.json`。

## 资料核对

规格里的说法逐条查过公开资料（2026-12-30）。对不上的，写明这里怎么处理。

**有出入的**

| 规格 | 查到的 | 这里的做法 |
|---|---|---|
| 用 `arecord -D plughw:0,0 -r 16000 -c 1 -f S16_LE` 录音 | 有人在真板上发现，这条命令在每个采样后面多塞一个 0，声音拉长一倍，语音识别全部失败 | 默认用 MaixPy 的 Recorder。命令保留，并自动去掉多余的 0 |
| 1B 约 0.6 秒，35B 约 0.8 秒以上，所以冲煮中用 1B | 同一个项目在真板上测得 35B 用 948 毫秒，只比 1B 慢 16 毫秒，准得多 | 按规格分级。上板后先用 `tools/compare_models.py 照片目录` 比一比，再决定要不要用 `SHARED_POUR_MODEL_VISION` 换成 35B。它量的是耗时和两个模型的分歧，不是准确率 |
| 一个 `FramePump` 一直拿着摄像头，最后关一次 | 官方笔记写的是拍完先 `close()` 再请求模型。它要防的是没关干净就重新打开，这会触发 `AX_POOL` 错误。真板项目的做法是一直拿着同一个 | 按规格做：只开一次，只关一次 |
| 800 万像素，`/dev/video0` | 有人拆到的是 400 万像素的 OS04D10，通过 MaixPy 打开。`/dev/video0` 没有找到确认 | 先试 MaixPy，再试 `/dev/video0`。640×480 就够用 |

**公开资料里没找到，照做了，上板时要确认**

- MaixCDK 自带的 OpenSSL 证书路径不对。指定系统证书在哪里都没有坏处。
- 电池供电时 5V 引脚掉到约 4.2V；镜头和屏幕在相反的两面。
- 内存低于 120 MB、每秒 8 到 12 帧：这是目标，不是测量结果。
- `MiniCPM-o-5.5`：只能通过 `SHARED_POUR_MODEL_OMNI` 自己填。
- `MiniCPM5-15B-A2.5B`：官方模型表里没有，但有两个真板项目在用。可以通过 `SHARED_POUR_MODEL_ROUTER` 填。
- 唤醒词：模型文件和接口来自第一代 MaixCAM 的文档。

**对得上的**：MAP 地址，自己的程序要用个人 Key，其余模型 ID，SSE 语音和括号里的语气，`run/busy` 标记，`AX_POOL` 警告，Harness 的配置路径和工具格式，应用打包方式，扬声器和麦克风会互相听见（以上来自官方笔记）；停表和去皮的字节（厂家协议）；`aplay -D plughw:0,1`（真板项目）。

**投稿表**（2026-12-31 看过）：能力边界和失败案例不是单独一题，而是第 12 题“实践过程与结论”的一部分。`export-submission` 仍然分成四段，每段的标题写明贴到第几题。

官方没有公布 Skill 清单的格式，所以 `skill.json` 里的工具沿用了 Harness 自定义工具的写法。

## 没有做的

- 不播放 MiniCPM-o 5 自己的声音，不支持在教练说话时打断。需要全双工就用 O5 Harness。
- 不在板上跑模型。板子只有 1 GB 内存，Linux 分到 447 MB，所以模型都走 MAP 云端，板上只做选帧、判断和播放。
- 没有用 IMU 和 PMOD。
- 实时语音只带提问开始时的那张图和那组读数。问变化很快的事情，答案可能慢一拍。
- 连接实时语音的 1 秒时限不包括域名解析。网络差时可能多等一会儿。

## 来源

官方：

- [MiniCPM 火种计划 S2 · 智能硬件赛道](https://www.openbmb.cn/docs/community/minicpm-spark-program-hardware)、[松果 CAM 介绍](https://www.openbmb.cn/docs/hardware/pineacam/introduction)
- [TheNight-Watch/pineacam-docs](https://github.com/TheNight-Watch/pineacam-docs)：上手、模型 API、CPM Harness、板端开发
- [OpenBMB/MiniCPM-V 的 API 说明](https://github.com/OpenBMB/MiniCPM-V/blob/main/docs/api.md)、[OpenBMB/MiniCPM-o-Demo](https://github.com/OpenBMB/MiniCPM-o-Demo)、[VoxCPM2 的 vLLM 说明](https://recipes.vllm.ai/openbmb/VoxCPM2)
- [BooKooCode/OpenSource](https://github.com/BooKooCode/OpenSource)：`bookoo_ultra_scale/protocols.md`
- MaixPy：[文档](https://wiki.sipeed.com/maixpy/doc/zh/README_MaixCAM2.html)、[源码](https://github.com/sipeed/MaixPy)；[MaixCDK 源码](https://github.com/sipeed/MaixCDK)和[应用规范](https://wiki.sipeed.com/maixcdk/doc/zh/convention/app.html)

在真板或真实服务上跑过的开源项目（只参考事实，没有复制代码）：

- [northpoleforce/pineacam-miner-isle](https://github.com/northpoleforce/pineacam-miner-isle)：录音填零、WAV 头、各模型耗时、内存
- [yangzhanyu1994/desk-greeter](https://github.com/yangzhanyu1994/desk-greeter)：Harness 和首页程序的关系
- [thomas-yanxin/YRobot](https://github.com/thomas-yanxin/YRobot)、[visithink/device-bridge](https://github.com/visithink/device-bridge)：MiniCPM-o 5 实时协议

其他：[ledondev520/shared-pour](https://github.com/ledondev520/shared-pour)（帧格式、称粉规则、状态接口），[GNU Unifont](https://unifoundry.com/unifont/)（点阵字）。
