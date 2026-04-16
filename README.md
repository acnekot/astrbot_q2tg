# astrbot_plugin_qq_tg_bridge

AstrBot 的 QQ 群 ↔ Telegram 群双向桥接插件。

因为群里使用了Q2TG的方案所以这个不会在更新，停止维护仅存档
（如果你会的话你自己改）

## 功能概览

- QQ 群与 Telegram 群双向转发
- 支持文本、图片、视频、语音、文件
- 支持 QQ 表情包 / Telegram sticker 转发与摘要
- 支持引用消息、编辑通知、反应通知、撤回同步
- 支持群内动态绑定、解绑、清空、状态查看
- 支持管理员通过“回复镜像消息”执行禁言 / 解禁 / 踢出
- 支持可选 MTProto 删除监听，用于 Telegram -> QQ 撤回同步

## 当前转发规则

- 以 `#` 开头的内容不转发
- bot 自己发回来的消息不再重复转发
- 纯语音消息会按当前格式单独处理
- 回复消息优先按镜像消息建立真实引用

## 回复格式

### Telegram 侧

```text
[发送者昵称]原消息
- - - - - - - - - - - 
[回复者昵称]回复
```

### QQ 侧

```text
[发送者昵称]原消息
----------
[回复者昵称]回复
```

### 纯语音格式

- `QQ -> TG`：先发语音，再回复这条语音发昵称
- `TG -> QQ`：按 QQ 侧媒体拆分逻辑发送，并尽量保留引用关系

## 快速开始

先确保 AstrBot 已接入两个平台实例：

- 一个 QQ / OneBot v11（通常为 NapCat）
- 一个 Telegram Bot

然后在插件配置页填写桥接规则：

```text
qq_platform_id|qq_group_id|telegram_platform_id|telegram_group_id
```

示例：

```text
qq-main|123456789|tg-main|-1001234567890
```

Telegram 话题群可写为：

```text
qq-main|123456789|tg-main|-1001234567890#42
```

## 插件市场安装

- 本插件目录已包含 MTProto 相关依赖声明与运行时补丁逻辑
- 上传到 AstrBot 官方插件市场时，请直接打包**插件目录根部全部文件**
- 安装后只需在插件配置页填写 `bridge_rules`，需要 Telegram -> QQ 撤回同步时再补 MTProto 参数
- 不需要再手改 AstrBot 的 `telegram` / `aiocqhttp` 核心源码

## 获取当前群 ID

在目标群里发送：

```text
/bridgeid
```

会返回：

- 平台类型
- 平台实例 ID
- 群 ID
- 会话 ID
- 可直接复制的桥接规则示例

## 群内命令

### 查询与帮助

```text
/bridge help
/bridgeid
/bridge status
/bridge list
/bridge toggle status
/namerefresh
```

### 绑定管理

```text
/bridge bind <target_platform_id> <target_group_id>
/bridge unbind <target_platform_id> <target_group_id>
/bridge clear
/bridge on
/bridge off
/bridge toggle on|off|status
```

说明：

- `/bridge bind`：把当前群绑定到对端群
- `/bridge unbind`：解绑当前群与指定对端群
- `/bridge clear`：清空当前群的全部绑定
- `/bridge on`：开启当前群桥接转发
- `/bridge off`：临时关闭当前群桥接转发
- `/bridge toggle on|off|status`：查看或切换当前群桥接开关
- `/bridge list`：查看当前群所有桥接目标
- `/bridge status`：查看绑定数、当前群开关状态与 MTProto 状态
- `/namerefresh`：强制刷新当前发送者的昵称引用头

### 撤回同步

```text
/bridge recall on
/bridge recall off
/bridge recall status
```

## 管理员动作

推荐方式是**回复镜像消息**后执行：

```text
/bridge mute 10m
/bridge unmute
/bridge kick
```

也支持显式写法：

```text
/bridge mute qq 123456789 10m
/bridge unmute telegram 8423965135
/bridge kick qq 123456789
```

注意：

- 这些命令需要 AstrBot 全局管理员权限
- bot 本身也必须在目标群拥有对应管理权限

## 媒体与文件说明

### QQ 表情包 / Telegram sticker

- QQ 表情包不再额外补发 `QQ表情包` 昵称头
- Telegram 静态 sticker 尽量按图片转发
- Telegram 动态 / 视频 sticker 会尽量转缩略图，至少保留摘要

### 语音

- `QQ -> TG`：会自动识别 QQ 语音真实格式，并转成 Telegram 可播放格式
- `TG -> QQ`：走 QQ 兼容的发送链路

### 文件

- Telegram 文件会尽量直接转发到 QQ
- QQ 文件转发依赖 NapCat `packetBackend`
- 如果 NapCat 未开启 `packetBackend`，QQ 侧文件可能只能看到摘要，无法拿到真实下载地址

## MTProto 撤回同步

如果要启用 Telegram -> QQ 撤回同步，需要在插件配置中补齐：

- `mtproto_delete_sync_enabled`
- `mtproto_platform_id_alias`
- `mtproto_api_id`
- `mtproto_api_hash`
- `mtproto_session_string`

如需代理，还可配置：

- `mtproto_proxy_type`
- `mtproto_proxy_host`
- `mtproto_proxy_port`
- `mtproto_proxy_username`
- `mtproto_proxy_password`
- `mtproto_proxy_secret`

生成 `mtproto_session_string` 可使用：

```bash
/home/neko/.local/share/uv/tools/astrbot/bin/python \
  /home/neko/文档/astrbot/data/plugins/astrbot_plugin_qq_tg_bridge/scripts/generate_mtproto_session.py
```

## 已知限制

- QQ 文件转发受 NapCat 配置影响较大
- 某些 Telegram 特殊 sticker 只能降级为缩略图或摘要
- 不同平台无法真正伪装成“原发送者头像 + 原身份”发消息，只能通过格式模拟
