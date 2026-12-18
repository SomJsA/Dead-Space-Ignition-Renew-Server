# 双人房间协议

请求为 `POST /v1/rooms/<操作>`，使用 UTF-8 JSON。房间和对局数据保存在进程内，重启服务器会结束房间。排行榜原数据库和账户数据库继续持久化。部署说明包含 HTTPS 入口及内测 HTTP 直连。

## 身份与席位

服务器设置访问令牌时，各请求都沿用 `Authorization: Bearer …`。房主发送已绑定设备的 `X-HLEIG-Platform` 和 `X-HLEIG-Device`，后者沿用 `/v2/xam` 的设备密钥。房间接口不会创建新账号或自动绑定设备。

房客凭房主发的邀请码加入。房客客户端在首次提交前生成 32 个随机字节，将小写十六进制写入 `guest_key`。同一次加入重试及后续请求均用这把密钥。邀请码仅承担入房授权，不能代替席位密钥。

| 操作 | 请求字段 | 结果 |
| --- | --- | --- |
| `create` | `mode`、`level`、`compatibility` | 房主固定为 1。返回当前房间和可用邀请码。 |
| `join` | `invite`、`guest_key`、`compatibility` | 房客固定为 2。第二个不同的房客无法占用已有席位。 |
| `state` | `room_id` | 拉取双方状态，并更新本方在线时间。 |
| `configure` | `room_id`、`revision`、`mode`、`level` | 房主修改关卡，重置准备状态。 |
| `ready` | `room_id`、`revision`、`ready` | 设置本方是否准备。 |
| `start` | `room_id`、`revision` | 双方在线且已准备时，进入 `loading` 并递增 `round`。 |
| `loaded` | `room_id`、`round`、`mode`、`level`、`initial_state` | 游戏根据实际加载结果提交。双方在线、所选关卡正确且初始状态一致才进入 `running`，第一个模拟帧为 0。 |
| `leave` | `room_id`、`round` | 房客离开会释放槽 2，房主离开会关闭房间。对方下一次轮询收到退出原因。 |
| `reset` | `room_id`、`revision` | 房主将已结束房间恢复为等待，保留在房人数并重置双方准备。 |

后续每个房客请求都附带 `guest_key`。`revision` 来自最近的房间快照，收到 `room_changed` 时刷新。兼容性字段使用 64 位小写十六进制字符，由双端基于相同游戏数据和同步协议生成。模式为 `trace-route`、`system-override` 或 `hardware-crack`。关卡为整数，客户端还需核对该版本实际关卡表。邀请码有效期为 10 分钟。在线判定为 15 秒，保留席位 120 秒。

加载从 `start` 起最多等待 300 秒。冷启动期间保留双方席位，轮询只更新在线状态，加载期限仍按开局时刻计算。超时结果为 `end.reason: "load_timeout"`，`end.pending` 列出尚未提交加载确认的席位。双方仍可回原房重新准备。提交错误模式或关卡会返回 `load_selection_mismatch`。已提交方使用同一份报告重试，直到双方加载完成或回合结束。

三个小游戏的 Windows 和 Android 启动器使用同一版本摘要。先写入 UTF-8 前缀 `HLEIG-ROOM-8\n`，再按以下顺序为每个文件追加一行。每行包含原样相对路径、一个 ASCII 空格、SHA-256 的小写十六进制，以及 LF 换行。对整段内容计算 SHA-256 即为 `compatibility`。当同步协议或实战模拟实现发生不兼容变更时，更新前缀中的版本号。

```text
default.xex
scripts/FrontEndScripts.sbn
SoftwareHack/mp_1.hack
SoftwareHack/mp_2.hack
SoftwareHack/mp_3.hack
SoftwareHack/Hack_3A_3B.hack
SoftwareHack/Hack_3B_5.hack
PacketAttack/mp_map1.tur
PacketAttack/mp_map2.tur
PacketAttack/mp_map3.tur
PacketAttack/mp_map4.tur
PacketAttack/mp_map5.tur
HardwareCrack/mp_test1.crack
HardwareCrack/mp_test2.crack
HardwareCrack/mp_test3.crack
HardwareCrack/mp_test4.crack
HardwareCrack/mp_test5.crack
```

## 帧编号和对局控制

`inputs` 请求含 `room_id`、`round`、`after`、`frames`。首次拉取用 `after: -1`；之后填本端最后一个已连续接收的帧号。发送每个样本为 `{"frame": 0, "pad": "…"}`，`pad` 为 12 字节小写十六进制，按网络字节序依次编码 16 位按钮、各 8 位左右扳机、各 16 位带符号的左摇杆 X/Y 与右摇杆 X/Y。每次最多 16 个样本。

服务器只发布两人输入齐全的连续帧，以 `inputs: [{"frame": 0, "p1": "…", "p2": "…"}]` 返回。样本可以原样重试。首个未配对帧为 `next_frame`。服务端保留最近 512 帧，允许提交不超过 `next_frame + 240` 的输入。游标过旧时返回 `frame_history_lost`，客户端需要状态恢复或退出。缺帧时客户端保持最后一个已确认的对局状态。

Trace Route 使用可选的 `trace: {"after": -1, "draft": []}` 扩展同步原版尾流判定，游标与输入帧游标独立。房主每执行完整的一帧，按顺序提交 `{"frame": 0, "bits": 9}` 这类记录。低两位对应 P1，随后两位对应 P2，0 表示该帧未调用判定，1 表示判定为否，2 表示判定为是。房客拉取同帧的输入和判定后才执行这一帧。服务端要求两路输入已配对、房主报告连续，重复报告必须保持原值。

活动对局可在同一 `inputs` 请求附带 `latency`。客户端生成 16 个随机字节，将小写十六进制写入 `latency.probe`，并记录本机单调时钟。对端下一次轮询在 `latency.to_echo` 收到该值，再通过 `latency.echo` 数组原样回传。发起端从 `latency.echoed` 读取回执并计算往返时间。只接受同一回合中自己仍在等待的 nonce，忽略重复回执。每席位最多保留八个探测，四秒后清除，轮询时可用空的 `latency` 对象收取待回执的数据。这个 RTT 包含双方经服务器交换输入时的轮询和网络开销。

原生客户端可为 `inputs` 和 `loaded` 请求指定 `Accept: application/vnd.hleig.room-frame-v1`。`loaded` 只返回头部，输入、尾流和回执数量均为零。成功响应字段依次为 `HLF1`、32 位回合号、席位、阶段、输入帧数、尾流帧数、待回执数量、已回执数量，后六个字段各一字节。随后为各输入帧的 32 位帧号和两份 12 字节手柄状态、各尾流帧的 32 位帧号和一字节判定、两组原始 16 字节 nonce。多字节整数使用网络字节序。阶段依次编码为等待、加载、对局、正在暂停、已暂停、正在恢复、正在结算、已结束和已关闭，从 0 开始。错误继续返回 JSON。

- `pause` 提交 `room_id`、`round` 和 `after_control`。服务器选择最近一个已配对帧作为暂停边界，刚开局时以第 0 帧为边界。需要指定边界的客户端可附发 `frame`。`after_control` 是客户端已看到的控制序号，首次为 0。双方同时发起暂停时使用第一个被接受的同一边界。超过该边界的未配对输入会清空。双方用 `control-applied` 回传 `room_id`、`round`、`frame`、控制 `sequence` 和 `state_hash`。一致后进入 `paused`。
- `resume` 提交暂停帧及相应的 `after_control`。双方在线并确认同帧状态后，服务器启动统一的 3 秒倒计时。状态在倒计时期间保持 `resuming`，`control.remaining_ms` 从 3000 降到 0。倒计时结束才开放下一帧的配对输入。同一控制序号的重复请求和确认不会重置倒计时。服务器在放行前判定席位离线时，`remaining_ms` 归零，保持 `resuming`，等两席均在线后重新给足 3 秒。收到旧控制序号的迟到命令时按当前控制序号和阶段校验。
- 启用批量输入的原生客户端可在 `loaded` 附带 `recover_stale_inputs: true`。双方均支持且已经配对过输入后，任一席连续 2 秒没有有效 `inputs` 请求时，服务器在最后一个已配对帧建立重连屏障，清除该帧之后尚未配对的输入。大厅的 `state` 请求独立于局内输入。双方核对该帧状态后，服务器自动发起恢复，完成两席确认和统一 3 秒倒计时后才接收重新采样的输入。对应控制响应含 `recovering: true`。
- `finish` 回传 `room_id`、`round`、已交换的结束 `frame`、`winner` 和 `state_hash`。双方一致后进入 `ended`。胜者是槽位 1、2，或代表平局的 0。状态摘要或结果冲突会结束并报错。

`Accept: application/vnd.hleig.room-frame-v2` 在输入、加载和结算的帧响应基础上增加控制信息，也适用于查询状态、暂停、恢复及控制确认。帧头为 `HLF2`，在帧和回执后追加 12 字节，依次为四字节控制序号、四字节边界帧、一字节动作、一字节确认掩码和两字节倒计时毫秒数。动作 1 为暂停、2 为恢复，掩码最低两位分别对应槽位 1、2，第三位用于标记重连屏障。未发起控制时，这 12 字节均为 0。原生输入请求同时发送 `wait_at_boundary: true` 及 `after_control`，以便在边界处读取控制状态。恢复后只接收当前控制序号的新输入。

`finish` 在两个版本的对应帧响应末尾加一字节确认值，双方结算一致时该值为 1。先收到的结算报告进入 `finishing`。另一席仍可拉取已配对的最后一帧和尾流判定。带 `wait_at_boundary: true` 的在途批次可以继续读取历史，未接受的后续样本会忽略。批次预先配对时，实际结算帧可以早于 `next_frame - 1`。双方可原样重试各自的结算报告。

游戏窗口关闭时可提交附带 `closing_game: true` 的 `leave`。活动对局记录首个离开的席位。房客先离开时结束本局，房主可回原房并重新邀请。房主先离开时关闭房间。已经结束或关闭的房间保留原始结果与席位状态，仍可确认游戏窗口关闭。大厅主动离房使用不带该字段的 `leave`。

区分大厅的游戏数据摘要和局内 HTTP 帧格式。HLEIG-ROOM-8 是当前启动器的摘要前缀，HLF1 与 HLF2 是服务端支持的响应格式。服务端按房间里的摘要匹配两个席位，允许同一实例同时为不同版本的房间服务。摘要不同的两席会收到 incompatible_build。

Godot 前端和 Xbox 直接重编译版均可通过原生玩法内核使用此协议。Godot 客户端须有相应玩法的房间入口，并使用与另一席相同的模拟版本和关卡数据。服务端同时校验开局状态与局内同步屏障。通过同一公网服务器连接时，两端使用现有的同一服务器地址和令牌。

## P2P 协商与成绩资格

启动器在 `create` 和 `join` 带 `peer: true` 表示可用 WebRTC 游戏数据通道。双方都支持时，`start` 返回 `transport: "negotiating"`。两席使用当前 `room_id` 和 `round` 调用 `peer-signal`。房主写入 SDP offer，房客读取后写入 SDP answer。响应的 `remote_sdp` 只提供另一席的描述。每个 SDP 最多 12,000 字符，仅在协商期间保留。

两端确认通道打开后分别提交 `direct: true`。服务器在两方确认后选定 `transport: "peer"`。任一方提交 `direct: false`，或 12 秒内没有两方确认，本轮固定走现有 `transport: "http"`。旧版客户端保持 HTTP。切换只发生在游戏加载前。P2P 回合由房主本机运行同一份帧配对、加载和暂停逻辑，房客经数据通道交换消息。双方的游戏进程都通过各自的 loopback 端口使用原 HLF1/HLF2 协议。正在使用 P2P 的回合不接受公网服的输入帧写入。各席定期向协调服发轻量的 `state`，游戏退出时可以报告弃权。

有已绑定设备的两席可在 `create`/`join` 中各带 `ranked: true`。房客仍需邀请码和席位密钥，并附绑定的设备头。服务端仅给两个不同的活跃账户签发各自的回合资格票，签发值在 P2P 协商完成时通过各席的 `peer-signal` 响应返回。

每席根据本机游戏结算调用 `peer-result`，提交 `frame`、`winner`、`state_hash`，有资格时还须提交该席 `ranking_ticket`。两份结算一致且账户仍有资格时，结果写入账户库 `peer_rank_matches`，状态为 `pending_review`。该记录尚未经过独立回放验证，现有榜单的写入和显示规则独立于它。

Windows 的 `HLEIG-Peer.exe` 只对 HTTPS 或本机 IPv4 loopback 服务启用。可通过 `HLEIG_P2P_STUN` 配置 STUN 地址，通过 `HLEIG_P2P_TURN`、`HLEIG_P2P_TURN_USER` 和 `HLEIG_P2P_TURN_PASSWORD` 配置受控的 TURN 服务。没有配置时会尝试可直接到达的本机候选地址，失败后使用现有 HTTP 房间。当前 Godot 游戏入口支持硬件破解 MP1。Windows Xbox 原前端沿用现有三种游戏入口。

## 自建服务器的快速匹配

客户端在房间接口使用 POST /v1/rooms/quick，附已绑定设备请求头、guest_key、compatibility、mode、level、frontend 和可选 peer。匹配不计排名，双方都需要已绑定的设备。只选择主动进入队列、玩法与关卡一致、兼容版本相同且房主在线的房间。旧的私人邀请房间不会进入队列。首个玩家得到槽位 1，第二个得到槽位 2，之后按原席位协议准备。等待中可离开，不可更改关卡。请求重试必须复用同一个 guest_key。选定后仍需双方准备和房主开始。

创建和加入也可声明 frontend（xbox 或 godot）。当前 Godot 仅允许 hardware-crack 第 1 关。邀请码不在自动匹配房间的响应中返回。客户端未指定自建服务时不尝试连接。
