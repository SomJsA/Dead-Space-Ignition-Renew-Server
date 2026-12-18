# HLEIG Ignition 私服

**Dead Space: Ignition Reignited · Community Server**  
[项目入口 / Project hub](https://github.com/SomJsA/HLEIG) · [下载 / Releases](https://github.com/SomJsA/HLEIG-Ignition-Private-Server/releases) · [独立构建 / Source release](SOURCE_RELEASE.md)

客户端不内置公网服务器。管理员自行部署，玩家手动填写服务器地址。局域网和同屏双人不需要部署本服务。

Self-hosted rooms, optional WebRTC negotiation and leaderboards. No hosted endpoint is bundled with either game client. LAN and local play do not require this service.

为 Windows 和 Android 版提供独立排行榜。相同数字识别码最多绑定 5 台设备，两端合计。同一识别码在各平台榜内共用最佳成绩。

第六台发起绑定时，服务端返回替换警告。玩家确认后，服务端移除最久未登录的设备，清除该设备提交的成绩并重新计算各榜的最佳成绩。其他设备的成绩保留。如果警告期间排序变化，须为当前候选重新确认。主动注销本设备则只释放绑定名额，保留其历史成绩。

识别码按十进制数字字符串处理，保留前导零。客户端发送识别码摘要及脱敏显示名，榜单不会收到完整数字。7 位或以上显示为 `123***789`，1 至 6 位显示为 `***`。Windows 与 Android 使用各自的本机标识，按服务器地址派生设备凭据。服务端不接收原始系统标识。

## 本机启动

```sh
python run.py --db data/leaderboard.sqlite3
```

启动器选择「自定义服务器」，填写 `http://127.0.0.1:8787`。其他设备需填写可访问的服务器地址。部署说明包含公网 HTTPS 和 TCP 8787 内测 HTTP 两种入口。 [部署说明](deploy/README.zh-CN.md)

## 数据与升级

升级后，旧客户端继续使用 `/v1`。新客户端用 `/v2/xam/` 绑定、登录、注销、读取、写入和同步成绩。已有共享账号的成绩保留在原榜。首次从仅有 /v1 的部署启用平台榜时，平台榜从空榜开始。已启用 /v2/xam 的部署沿用平台榜和设备绑定。

原数据库文件保存旧榜单。同目录的 `<数据库文件名>.accounts.sqlite3` 保存新账号、设备绑定和设备成绩。备份或迁移时先停止服务，再一起复制这两个文件。Docker 部署时两者均位于数据卷内。

同一服务请给 Windows 和 Android 客户端配置同一个地址。数字识别码用于内部榜单归属与绑定，容易猜中的短码不适合充当身份验证凭据。

## 异屏联机

双人房间使用本服务原有 HTTP 入口。已绑定设备的房主创建房间，房客凭邀请码占用槽 2。同一套服务支持 Xbox 直接重编译版和已接入房间的 Godot 前端版。同房需要两端的玩法版本和关卡数据摘要一致。双端游戏接入和验收进度见 [双人房间协议](ROOM_API.md)。

## 回归验证

```sh
python -m unittest discover -s tests -q
```
