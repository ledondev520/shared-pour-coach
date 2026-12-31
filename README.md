# 分杯 · AI 陪同手冲教练

手冲时双手都占着，眼睛要同时看水流、看秤、看时间。shared-pour-coach 架在吧台边，看着滤杯，读着电子秤，只在需要的时候说一句话。它运行在松果 CAM（PineaCAM）上，看图、听懂和说话交给 MiniCPM。

A hands-free pour-over coach for the PineaCAM, built on MiniCPM. [English summary](#english-summary)

> **进度**：软件写完，离线验证通过。松果 CAM 实机、真实 MAP 接口和蓝牙秤都还没有接过，见[已验证和未验证](#已验证和未验证)。

| 待机 | 扫豆袋 | 称粉 | 冲煮 | 复盘 |
|:-:|:-:|:-:|:-:|:-:|
| <img src="docs/hud/1-idle.svg" width="150" alt="待机：当前的豆子和配方"> | <img src="docs/hud/2-bean-scan.svg" width="150" alt="扫豆袋：读出豆名、产地、处理法"> | <img src="docs/hud/3-prep-dose.svg" width="150" alt="称粉：锁定粉量，换算水量"> | <img src="docs/hud/4-brewing.svg" width="150" alt="冲煮：重量、流速、提醒"> | <img src="docs/hud/5-review.svg" width="150" alt="复盘：三项分数和下一杯建议"> |

## 一杯咖啡，五个阶段

| 阶段 | 冲煮者 | 教练 | 用到的模型 |
|---|---|---|---|
| 待机 `IDLE` | 点“开始”或“扫豆袋” | 显示吧台当前的豆子和配方，冲过的豆子再加一行上次的结论 | |
| 扫豆袋 `BEAN_SCAN` | 把豆袋放进画面 | 读出豆名、产地、处理法、烘焙日期。没有配方的豆子按处理法给一份默认配方 | MiniCPM-OCR |
| 称粉 `PREP_DOSE` | 倒粉 | 5 到 45 克稳住 1.2 秒就锁定，按粉量换算水量。冲滤纸的水不会被当成粉 | |
| 冲煮 `BREWING` | 注水、随口提问 | 提前 2 秒报下一段。秤和画面对得上才纠错。液面还高就推迟下一段 | MiniCPM-V 1B、MiniCPM-o、MiniCPM5 |
| 复盘 `POST_BREW_REVIEW` | 给镜头看粉床，点“偏酸”“均衡”“偏苦”，或者说一句口感 | 闷蒸、稳流、收尾三项分数，加上下一杯怎么改 | MiniCPM-V 35B、MiniCPM5 |

秤一开始计时，教练就进入冲煮阶段，不管当时停在哪一步。

### MiniCPM 的判断改变了什么

秤只知道倒进去多少水。下面这些只有画面看得出来：

| 情况 | 秤 | MiniCPM-V 看什么 | 教练怎么做 |
|---|---|---|---|
| 水冲到滤纸 | 看不出 | 水柱落点 | 提醒收回中心，记进下一杯建议 |
| 该注水了，液面还高 | 看不出 | 液面高低 | **推迟下一段注水**，最多 12 秒 |
| 闷蒸有干粉，或几乎不鼓泡 | 看不出 | 粉床表面 | 提醒补湿，或到点就注 |
| 粉床冲出坑 | 只看得到流速 | 坑洞和水道 | 提醒绕小圈放细 |
| 冲完后粉床偏斜、挂壁、细粉堵塞 | 看不出 | 湿粉床 | 决定下一杯改研磨还是改注水 |

示例的那一杯里，第 3 段该注水时画面显示液面还高，教练把它推迟了 9.4 秒。同一份记录拿掉摄像头，教练就不会推迟，也指不出水冲到了滤纸。`tools/check_demo.py` 每次都会核对这一点。

这些判断也写在屏幕上。冲煮时，顶部的标记显示“视觉正常”“冲壁纠偏”“高液面停”或“仅按秤走”，下面一行写明是哪个模型、让教练做了什么。用离线规则代答时，那一行以“离线代”开头。

### 这一杯教下一杯

每冲完一杯，配方、实测、粉床、口感和分数都存进本机的 `runs/coach.sqlite3`。下次扫到同一支豆子，教练先说上次该改什么，例如“上次偏酸，研磨细半格”，待机屏幕上也看得到。半途取消的杯子留在历史里，但不参与建议。数据库坏了或写不进去，只在终端提示一次，不影响冲煮。

## 先离线跑一遍

只要 Python 3.10 以上。不用装包，不用硬件，不用联网，也不用 Key。

```bash
git clone https://github.com/ledondev520/shared-pour-coach
cd shared-pour-coach
python3 tools/check_demo.py          # 单元测试、示例回放、评测、演示页，一次核对完，要一两分钟
python3 -m shared_pour_coach replay  # 只看示例的那一杯：什么时候说了什么
```

在线直接打开交互演示页：<https://ledondev520.github.io/shared-pour-coach/>（或本地打开 `docs/sample/index.html`），可以点每一句提示，看当时的屏幕、曲线和模型给的依据。

其他命令：

| 命令 | 作用 |
|---|---|
| `python3 -m shared_pour_coach doctor` | 看这台机器有哪些硬件可用。加 `--check-models` 联网核对模型 ID |
| `python3 -m shared_pour_coach replay 文件 --hud 目录 --audit 文件` | 回放自己的记录，存下每句提示的截图和审计记录 |
| `python3 -m shared_pour_coach eval` | 跑 57 个合成场景。加 `--only 场景` 只看一个 |
| `python3 -m shared_pour_coach render-hud` | 把五个界面画成 PPM、PNG、SVG 和 HTML |
| `python3 -m shared_pour_coach fetch-status` | 读一次吧台状态接口，只读 |
| `python3 -m shared_pour_coach serve-web --sandbox` | 在浏览器里点着冲一杯，不要硬件。打开 <http://127.0.0.1:8766/> |
| `python3 -m shared_pour_coach export-submission` | 按 S2 投稿表的问题导出四段文字。加 `--out 文件` 存下来，`.json` 结尾就存 JSON |
| `python3 -m shared_pour_coach warm-tts` | 提前合成 24 句固定提示，要 Key。加 `--dry-run` 只看缓存里有哪几句 |
| `python3 tools/compare_models.py` | 用同一批画面比较 V 1B 和 V 35B 的耗时和分歧，要 Key。加 `--offline` 只检查工具本身 |
| `python3 -m shared_pour_coach live` | 真实冲煮，默认 dry-run。加 `--web` 同时开网页控制台 |
| `python3 -m shared_pour_coach serve-tools` | 给 O5 Harness 用的本机工具服务 |

## 架构

```mermaid
flowchart TB
    scale["BOOKOO 电子秤"] -- "方式 A：蓝牙直连" --> engine
    scale -. "方式 B：蓝牙" .-> esp["ESP32-S3 网桥<br>和吧台网站（已有）"] -. "只读轮询" .-> engine
    cam["摄像头"] --> gate
    mic["麦克风"] --> hear

    subgraph models["MiniCPM"]
        hear["听和理解<br>MiniCPM-o 5、MiniCPM5"]
        see["看<br>OCR、V 1B、V 35B"]
        say["说<br>VoxCPM2"]
    end

    subgraph coach["松果 CAM 或电脑"]
        gate["FrameGate<br>挑出值得看的画面"]
        engine["CoachEngine<br>五阶段状态机"]
        guard["CoachFusionGuard<br>秤和画面对得上才说"]
    end

    gate --> see --> guard
    hear --> engine
    engine <--> guard
    guard --> say --> speaker["扬声器"]
    guard --> hud["640×480 屏幕"]
    engine --> audit["审计 JSON<br>同步默认 dry-run"]
```

核心只用 Python 标准库。模型换成一套固定规则（`providers/offline.py`）就能离线回放，走的是同一个状态机。规则、数据格式和取舍见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

### 硬件对照

| | Mac / Linux 开发机 | 松果 CAM（AX630C） | ESP32-S3 网桥（已有） |
|---|---|---|---|
| 负责什么 | 开发、回放、接 USB 外设 | 吧台边的教练 | 把秤的数据送到吧台网站 |
| 秤 | `poll` 读网站，或 `ble` 直连（bleak） | `ble` 直连，或 `poll` | 蓝牙接秤，10 Hz 上传 |
| 摄像头 | OpenCV：`--camera 0` 或 `/dev/video0` | MaixPy `camera` | 无 |
| 屏幕 | `--display 目录`，用浏览器看 | MaixPy `display`，每秒最多 10 帧 | 无 |
| 操作 | `--keys`，在终端里打字 | 触摸屏和板上按键 | 无 |
| 录音 | sounddevice 或 `arecord` | MaixPy `audio.Recorder` | 无 |
| 播放 | `afplay` 或 `aplay` | `aplay -D plughw:0,1` | 无 |
| MiniCPM | MAP API，或离线规则 | MAP API。内存 1 GB，模型不在板上跑 | 无 |

**秤同一时间只接受一个蓝牙连接。** 松果 CAM 直连之前要先关掉 ESP32-S3。ESP32-S3 开着的时候用 `--scale poll`，从网站读同一份数据。

### 模型分工

| 用途 | 默认模型 | 环境变量 | 什么时候调用 | 时限 | 不可用时 |
|---|---|---|---|---|---|
| 豆袋识别 | `MiniCPM-OCR-1.0` | `SHARED_POUR_MODEL_OCR` | 扫豆袋，最多 6 次 | 20 秒 | 用默认配方 |
| 识别没把握时再读一遍 | `MiniCPM-V-4.7-1B` | `SHARED_POUR_MODEL_OCR_ASSIST` | OCR 置信度低于 0.6 | 10 秒 | 请对方靠近再拍 |
| 冲煮画面 | `MiniCPM-V-4.7-1B` | `SHARED_POUR_MODEL_VISION` | FrameGate 选中的画面 | 6 秒 | 只按秤和时间提醒 |
| 粉床复盘 | `MiniCPM-V-4.7-35B-A3B` | `SHARED_POUR_MODEL_BED` | 冲完后，最多 3 次 | 25 秒 | 按秤复盘 |
| 语音问答 | `minicpm-o5-realtime` | `SHARED_POUR_MODEL_OMNI` | 点屏幕或喊唤醒词之后 | 1 秒没动静就放弃 | 1B 模型看画面和读数，说现在该做什么 |
| 指令和口感 | `MiniCPM5-2B` | `SHARED_POUR_MODEL_ROUTER` | 有一句文字要理解时 | 6 秒 | 请对方再说一次 |
| 说话 | `VoxCPM2` | `SHARED_POUR_MODEL_TTS` | 固定句子提前存成 WAV，临时的句子现合成 | 4 秒 | macOS `say`，再不行就用提示音 |

模型 ID 以 `GET /v1/models` 为准，`doctor --check-models` 会逐个核对。返回 402 或 429 之后，同一个模型停用 30 秒。

## 在电脑上接真实外设

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-live.txt
export MAP_API_KEY=…          # 个人 MAP Key，不要写进代码或提交到仓库
python3 -m shared_pour_coach doctor --check-models
python3 -m shared_pour_coach live --camera 0 --display runs/screen --mic touch --keys
```

用浏览器打开 `runs/screen/index.html` 看 HUD。在终端里打 `scan`、`start`、`next`、`cancel` 代替触摸，打 `listen` 再对着麦克风说话，或者直接打一句话。秤默认从网站读，自己有蓝牙就用 `--scale ble`。

没有 Key 时用 `--provider none --camera none`，只按秤和时间提醒。

### 网页控制台

一个页面，电脑和手机宽度都能用：当前的屏幕（可以点）、秤的读数、每次模型调用看到了什么和改变了什么、历史和分数曲线、审计记录、投稿文字。

| 命令 | 背后是什么 |
|---|---|
| `serve-web --sandbox` | 示例的那一杯，离线规则代答。冲第二杯就能看到上一杯的结论。关掉就忘 |
| `live --web` | 正在冲的这一杯，包括摄像头和真实模型的判断 |
| `serve-web` | 只读跟随吧台网站上的秤，没有摄像头 |

默认地址是 `http://127.0.0.1:8766/`，只有本机打得开。从别的电脑看板子上的 `live --web`，用 `ssh -L 8766:127.0.0.1:8766 root@<板子IP>`。

## 松果 CAM 上板清单

以下步骤按官方文档和社区实测写成，**还没有在板子上走过**。每一步都写了看到什么算通过，不通过就停下来先解决。

**0. 摆放**

- [ ] 用 Type-C 供电，不要靠电池演示（电池供电时 5V 引脚会掉到约 4.2V）。
- [ ] 镜头和屏幕在机身两面。用 1/4 英寸螺口的鹅颈支架，从滤杯斜上方约 45 度往下拍，屏幕朝着冲煮者。

**1. 连上板子**

- [ ] `ssh root@<板子IP>`，默认密码 `sipeed`，先用 `passwd` 改掉。
- [ ] `date` 的日期正确。日期不对，HTTPS 会失败。
- [ ] 记下 `cat /boot/ver` 和 `free -m`，后面要对比。

**2. 安装**

```bash
# 在电脑上，仓库根目录
ssh root@<板子IP> mkdir -p /maixapp/apps/shared_pour_coach
scp -r packaging/shared_pour_coach/* shared_pour_coach root@<板子IP>:/maixapp/apps/shared_pour_coach/

# 在板子上
python3 /maixapp/apps/gen_app_info.py && sync
bluetoothctl power on
pip install bleak
cd /maixapp/apps/shared_pour_coach && python3 -m shared_pour_coach doctor
```

- [ ] `doctor` 里除了 `MAP_API_KEY` 和预存语音，其余都是“有”（`HUD 字体` 在未装 Pillow 时会显示自带点阵字，板上只需 `pip install bleak`）。首页出现“分杯教练”图标。

**3. Key 和模型**

在板子上新建 `/root/shared_pour_coach.env`，执行 `chmod 600 /root/shared_pour_coach.env`，内容是：

```bash
MAP_API_KEY=你的个人 Key
```

这里必须是在 MAP 控制台创建的个人 Key。板子扫码绑定得到的凭证只给预装应用和 O5 Harness 用。启动器直接解析这个文件（不经过子 shell），支持 `KEY=VALUE`、`export KEY="VALUE"`、单双引号、空行和 `#` 注释（含引号外的行内 `#` 注释），同一份文件既能给首页启动器读，也能用下面的命令导入当前 SSH：

```bash
set -a; . /root/shared_pour_coach.env; set +a
python3 -m shared_pour_coach doctor --check-models
```

- [ ] 每个角色都是“有”。`omni` 可以是“？”，实时模型可能不在列表里。出现“无”就按提示换成服务器真正提供的 ID。

**4. 吧台状态和只接秤**

先核对一次吧台状态接口（只读）。若使用本地或测试吧台服务，先在环境变量或 `/root/shared_pour_coach.env` 里设 `SHARED_POUR_URL=http://<地址>`（同时作用于状态读取和笔记写入；显式传 `--url` 或 `--scale poll:URL` 可单独覆盖）：

```bash
python3 -m shared_pour_coach fetch-status
```

- [ ] `fetch-status` 返回吧台状态 JSON（包含当前豆子和配方）。如果吧台接口暂时离线或不可达，不必卡住：蓝牙直连模式下终端会记录一次 `[吧台] 状态接口不可用: …`（恢复后会记录 `[吧台] 恢复正常`），称粉和冲煮会继续离线运行并自动退回默认配方。

关掉吧台的 ESP32-S3。从 SSH 运行之前要让首页让出屏幕（如果期间 SSH 断开导致黑屏，重新连上 SSH 执行 `systemctl start launcher.service` 或重启板子即可恢复首页）：

```bash
systemctl stop launcher.service
python3 -m shared_pour_coach live --scale ble --provider none --camera none
```

- [ ] 右上角显示“秤在线”和电量。放 15 克左右的东西稳住一秒，屏幕锁定粉量。
- [ ] 按秤的计时键后进入冲煮界面。
- [ ] 按 Ctrl-C 或板上按键能退出，`/maixapp/modelbest/run/busy` 不再存在。

**5. 摄像头和画面**

```bash
python3 -m shared_pour_coach live --scale ble --camera maix
```

- [ ] 长按屏幕进入扫豆袋，画面里看得到豆袋，几秒后报出豆名。
- [ ] 退出再进一次，摄像头照常工作，板子没有重启。
- [ ] 滤杯只占画面一小块时，用 `--roi x,y,w,h` 裁剪，四个数都是 0 到 1 的比例。

**6. 声音**

```bash
python3 -m shared_pour_coach live --scale ble --camera maix --mic touch
```

- [ ] 点屏幕下方的横条，听到提示音后问一句，能得到回答。
- [ ] 播放时不录音，录音时不播放，教练不会听到自己。

**7. 从首页启动，冲一杯真的**

先趁首页还停着，在 SSH 里直接跑一次首页同款入口，确认 `/root/shared_pour_coach.env` 和 `SHARED_POUR_ARGS` 解析正常（能正常进界面后按 Ctrl-C 退出），再恢复首页：

```bash
python3 /maixapp/apps/shared_pour_coach/main.py
systemctl start launcher.service
```

- [ ] 预检无报错退出；再点首页“分杯教练”图标，冲完一杯，`/maixapp/apps/shared_pour_coach/runs/` 里出现审计记录。
- [ ] 如果参数写错或依赖缺失，首页会直接弹出错误提示而不是静默退出。
- [ ] 看审计里 `model_calls` 的 `latency_ms` 和 `error`。时限太紧就换模型。
- [ ] 冲煮时另开一个 SSH 看内存：`ps -C python3 -o rss,args`，目标是低于 120 MB。

**8. 自动停表**

前面都正常以后，在 `/root/shared_pour_coach.env` 里加一行 `SHARED_POUR_ARGS="--no-dry-run"`（默认仍是 dry-run，不会自动停表）。

- [ ] 提起滤杯约 1.2 秒后，秤自己停止计时。

**9. 唤醒词（可选）**

把 `SHARED_POUR_ARGS` 改成包含 `--mic keyword`，喊“教练”代替点屏幕（启用 `--mic` 需要 `/root/shared_pour_coach.env` 里已配置 `MAP_API_KEY`，否则启动器会拒绝启动并在屏幕上提示原因）。这部分按第一代 MaixCAM 的文档写成，识别不稳就继续用触摸。

### 触摸怎么用

| 界面 | 按钮 |
|---|---|
| 待机 | “开始”“扫豆袋”，开了 `--mic` 时还有“问教练” |
| 扫豆袋、称粉 | “重扫”“开始” |
| 冲煮 | 没有按钮，点了没有反应，免得误触 |
| 复盘 | “偏酸”“均衡”“偏苦”。点完马上改下一杯的建议并存下来，点错了再点一次 |

按钮边缘外一两毫米也算点中。没接模型时不显示“扫豆袋”和“重扫”。不点按钮，用手势也行：

| 手势 | 作用 |
|---|---|
| 点空白处 | 开始，或进入下一步 |
| 点下方横条 | 说话（开了 `--mic` 时） |
| 长按空白处 | 待机和称粉时扫豆袋；冲煮时提前结束，进入复盘；其他时候取消 |

## 接进 O5 Harness

松果 CAM 自带的 O5 Harness 让 MiniCPM-o 5 直接看、听、说，还能边说边听。本项目可以给它提供工具：读秤、去皮、停表、查配方、记口感。摄像头、麦克风和扬声器同一时间只能给一个程序用，所以它和“分杯教练”应用二选一。

```bash
# 先在首页退出 O5 Harness，它退出时会改写配置
cd /maixapp/apps/shared_pour_coach
python3 -m shared_pour_coach serve-tools \
  --merge-config /maixapp/modelbest/current/apps/map_omni_cam2/config.example.json > /root/o5_config.json
nohup python3 -m shared_pour_coach serve-tools --scale ble > /root/coach-tools.log 2>&1 &
echo $! > /root/coach-tools.pid
curl http://127.0.0.1:8765/
# 停止服务时发 SIGTERM，让它先释放秤唯一的蓝牙连接（不要用 kill -9）
kill -TERM "$(cat /root/coach-tools.pid)" && rm -f /root/coach-tools.pid
```

然后在首页打开 O5 Harness。它的日志 `o5_harness_rs.log` 会列出被跳过的工具。

- 已经改过 `/root/o5_config.json` 的话，对它执行 `--merge-config`，把结果写到另一个文件再改名。不要直接写回正在读的文件。
- 工具服务要从 SSH 启动。社区实测，Harness 启动时会清理首页程序，从首页图标启动的进程会被一起结束。
- `curl http://127.0.0.1:8765/` 会返回 `dry_run`、`sync_write_armed`、`scale_online` 和 `scale_error`，启动后可以立刻确认安全开关和蓝牙秤状态。
- `tare_scale` 和 `stop_timer` 默认只回答“没有执行”。加 `--no-dry-run` 才会真的控制秤。
- 退出后台服务时用 `SIGTERM`（`kill -TERM`），不要用 `kill -9`，以免电子秤唯一的蓝牙连接被占住。

合并进去的内容见 [harness/o5_config.coffee.json](harness/o5_config.coffee.json)。

## 作为 Skill 调用

每次调用一个工具，进出都是 JSON：

```bash
python3 skill/cli.py scan_bean  --json '{"image_path": "eval/fixtures/bag.json"}'
python3 skill/cli.py coach_step --json '{"timer_s": 41, "weight_g": 82, "flow_gps": 4.4, "image_path": "eval/fixtures/wall_pour.json"}' --session runs/cup.jsonl
python3 skill/cli.py review_bed --json '{"image_path": "eval/fixtures/bed_tilted.json"}'
python3 skill/cli.py ask_coach  --json '{"question": "总水量改成 240 克"}'
python3 skill/cli.py fetch_bar_status
```

设置了 `MAP_API_KEY` 就用真实模型，否则用离线规则，结果里的 `provider` 写明是哪一个。官方文档没有规定 Skill 清单的格式，所以 [skill/skill.json](skill/skill.json) 里的工具沿用 O5 Harness 自定义工具的写法。

## 离线评测

57 个合成场景，同一个状态机跑两遍。对照组只有计时器和秤，教练组多了画面和语音。

| 指标 | 计时器 + 秤 | 多模态教练 |
|---|---|---|
| 秤看得见的错误，指出，中位延迟 | 5/5，1.9 s | 5/5，1.9 s |
| 只有画面看得见的错误，指出，中位延迟 | 0/16 | 14/16，3.0 s |
| 误报 / 全部纠错提示 | 0/5 | 0/26 |
| 分段播报 | 173/173 | 173/173 |
| 每分钟说话次数，中位 / 最高 | 2.8 / 5.3 | 3.6 / 5.3 |

15522 帧画面里只送出 1728 帧（11%）给视觉模型，覆盖全部 31/31 条引擎策略。教练漏掉的两个错误是浓雾里的冲壁和很浅的坑，那时它选择不说。语音改配方的场景（如 `set_stages` 中冲煮者开口把十段改成三段）里，对照组听不见语音，因配方漂移触发的提示单列在 `voice_drift` 中，不计入对照组主表误报，原始 `said` 记录仍保留在结果文件里。

**这些数字只说明离线流程可靠，不代表 MiniCPM 的识别准确率，也不是松果 CAM 的实机成绩。** 场景是程序画出来的，模型是一套固定规则代答的。换成真实模型之后，要用真实画面重新评测。评测方法见 [ARCHITECTURE.md](docs/ARCHITECTURE.md#评测)，原始结果见 [eval/benchmark_result.json](eval/benchmark_result.json)。

## 安全开关

| 设置 | 默认 | 作用 |
|---|---|---|
| `--no-dry-run` | 关 | 允许给秤发停表和去皮 |
| `SHARED_POUR_SYNC_WRITE=1` | 关 | 和上一项**同时**打开，冲完才会写进 withkeya.com 的笔记 |
| `MAP_API_KEY` | 空 | 个人 MAP Key，只从环境变量读，不进日志和审计 |
| `SHARED_POUR_MAP_BASE_URL` | `https://api.modelbest.cn` | 换成别的 OpenAI 兼容服务，例如自己的 vLLM |

withkeya.com 的写入接口不需要登录，所以防误写只能靠本机这两道开关。没有打开时，本来要发的内容记在 `runs/outbox.jsonl`。有两样东西从来不发：已有笔记的 `notes`（服务器会覆盖别人写的字）和评论（会触发付费的 AI 回复）。

网页控制台没有登录，默认只听 127.0.0.1，并且拒绝别的网站借浏览器发来的操作。它不能去皮、停表，也不能打开上面的开关。`serve-web --host` 换成别的地址之后，同一个网络里的人都能看、能点。

其他环境变量：`SHARED_POUR_URL`（吧台网站地址，同时作用于状态读取和笔记写入，默认 `https://withkeya.com/coffee`）、`SHARED_POUR_SPEAKER` 和 `SHARED_POUR_MIC`（ALSA 设备名）、`SHARED_POUR_CACHE`（预存语音的目录）、`SHARED_POUR_FONT`（HUD 字体）。

## 已验证和未验证

| 内容 | 状态 |
|---|---|
| BOOKOO 解码、称粉锁定、状态机、融合、HUD、审计、Skill、工具服务 | 单元测试通过：Linux x86_64，Python 3.12。3.10 上跑过较早的版本 |
| 触摸按钮、冲煮记忆、网页控制台、投稿导出、`warm-tts`、`compare_models.py` | 单元测试通过：Linux x86_64，Python 3.12。3.10 只核对过用到的语法和标准库 |
| 网页控制台的页面 | 在 Chrome 里点过沙盒，宽 1280 和 390 像素 |
| 示例回放、57 个合成场景 | 可重复。较早的版本在 Python 3.10 和 3.12 上结果逐字节相同 |
| withkeya.com 状态接口 | 真实读取过，只读 |
| MAP 对话、语音 SSE、实时语音 WebSocket | 只对过本机的模拟服务器 |
| 松果 CAM 的摄像头、屏幕、触摸、录音、播放、按键 | 只对过模拟的 MaixPy 接口 |
| 蓝牙直连、停表和去皮 | 只对过模拟的 bleak。命令字节来自厂家公开的协议 |
| O5 Harness | 配置按官方文档生成，没有接过真的 Harness |
| macOS、aarch64 | 没有跑过 |

规格里有几处和公开资料对不上，处理方式写在 [ARCHITECTURE.md 的资料核对](docs/ARCHITECTURE.md#资料核对)里。

## 目录

```text
shared_pour_coach/
  engine/      状态机、称粉锁定、FrameGate、CoachFusionGuard、评分
  hal/         秤、摄像头、声音、屏幕、板子（占用标记、触摸、按键）
  providers/   MiniCPM 接口、实时语音、离线规则、回复解析
  web/         网页控制台的页面
  session.py   回放和实时两种主循环
  store.py     冲煮记忆，本机 SQLite
  web_server.py  网页控制台的接口和沙盒
  evidence.py  每次模型调用改变了什么
  submission.py  投稿文字，由示例和评测结果生成
  harness.py   Skill 和 O5 Harness 共用的工具
  sync.py      吧台笔记同步，默认 dry-run
eval/          合成场景、评测、示例记录
skill/         Skill 入口和清单
harness/       O5 Harness 配置模板
packaging/     松果 CAM 应用包
tools/         一键核对、模型比较、演示页和字库的生成脚本
docs/          架构、90 秒演示脚本、演示页、HUD 图
```

改了规则、场景或界面之后，重新生成产物：

```bash
python3 eval/scenarios.py && python3 eval/benchmark.py && python3 tools/build_showcase.py
python3 -m unittest discover -s tests
```

## English summary

shared-pour-coach watches a pour-over through the PineaCAM's camera, reads a BOOKOO Themis Ultra scale at 10 Hz, and speaks one short sentence only when it helps. It walks through five phases: idle, bean-bag scan, dose lock, brewing, review.

- **What MiniCPM adds.** The scale only knows how much water went in. MiniCPM-V sees where the stream lands, how high the slurry stands and what the bed looks like. Its judgement changes the next step: a pour is held back while the slurry is still high.
- **What it remembers.** Every finished cup goes into a local SQLite file. Scan the same beans again and the coach opens with what the last cup taught, for example to grind half a step finer.
- **Click through a brew.** `python3 -m shared_pour_coach serve-web --sandbox` opens a console on `http://127.0.0.1:8766/` with the device screen, every model call and what it changed. No hardware needed.
- **Try it offline.** `python3 tools/check_demo.py` needs Python 3.10+ and nothing else. It runs the tests, replays a demo cup, reruns the benchmark and checks the showcase page, `docs/sample/index.html` (open it locally).
- **Safe by default.** `live` is a dry run: no scale commands, no writes to the public notebook.
- **What is not proven yet.** Benchmark scenes are synthetic and a rule-based stand-in answers for the models. The numbers check the offline harness, not MiniCPM's accuracy and not live PineaCAM hardware. No real board, MAP endpoint or Bluetooth scale has been connected so far.

Details, in Chinese: [architecture](docs/ARCHITECTURE.md), [90-second demo storyboard](docs/DEMO_STORYBOARD_90S.md).

## 许可

代码用 [MIT](LICENSE)。HUD 内置的点阵字取自 GNU Unifont，用 [SIL OFL 1.1](shared_pour_coach/hal/assets/UNIFONT-LICENSE.txt)。资料来源列在 [ARCHITECTURE.md](docs/ARCHITECTURE.md#来源)。

本项目准备参加「MiniCPM 火种计划 S2 · 智能硬件赛道」。上游项目是 [ledondev520/shared-pour](https://github.com/ledondev520/shared-pour)。
