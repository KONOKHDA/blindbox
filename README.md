# astrbot_plugin_gacha

## WebUI

插件现在提供了一个基于 AstrBot 原有端口的 WebUI 管理台，用于查看图库概览、筛选记录、预览素材、上传本地文件和删除记录。

推荐入口：

- `/gacha-webui.html`

规范入口：

- `/api/plug/astrbot_plugin_gacha/webui`

兼容别名：

- `/api/plug/astrbot_plugin_gacha/ui`

页面能力：

- 查看总记录数、图库数量和类型分布
- 按图库、关键字、素材类型筛选记录
- 预览图片、GIF、视频和语音
- 通过 WebUI 上传本地图片、GIF、语音和视频到指定图库
- 在 WebUI 中删除单条记录

一个基于图库的 AstrBot gacha 插件。

它支持把不同类型的素材存进指定图库，再通过 `来只xx` / `来个xx` 随机抽取。当前支持的素材类型包括：

- 普通图片
- GIF 图片
- 语音
- 视频

## 功能

- 引用图片、GIF、语音或视频消息后发送 `添加xx`，把对应素材加入 `xx` 图库
- 直接携带图片或 GIF 发送 `添加xx`，把素材加入 `xx` 图库
- 发送 `来只xx` 或 `来个xx`，从 `xx` 图库随机抽取一条素材并发出
- 默认在 30 秒后自动撤回 bot 发出的消息，可在 AstrBot 仪表盘调整
- 同一会话内最多同时保留 3 条 bot 发出的消息，超过时优先撤回最早的一条
- 引用 bot 发出的消息并发送 `查` / `查询`，查看添加人 ID 和添加时间
- 管理员引用 bot 发出的消息并发送 `删除`，从图库中删除对应素材
- 支持群聊访问控制与图库规则

## 使用方式

### 添加普通图片 / GIF

1. 引用一条图片 / GIF 消息
2. 发送：`添加猫猫`

也支持在同一条消息里直接带图或 GIF 发送 `添加猫猫`。

说明：

- 普通图片超过 `max_image_size_mb` 后会自动压缩再保存
- GIF 不压缩，单个文件不能超过 `max_gif_size_mb`

### 添加语音

1. 引用一条语音消息
2. 发送：`添加语音包`

说明：

- 语音会按原文件保存，不做转码和压缩

### 添加视频

1. 引用一条视频消息
2. 发送：`添加整活`

说明：

- 视频超过 `max_video_size_mb` 时会尝试用系统 `ffmpeg` 压缩后再保存
- 如果系统未安装 `ffmpeg`，超限视频会被拒绝

### 抽取素材

- `来只猫猫`
- `来个猫猫`

命中访问控制时，返回文案尽量保持简洁：

- 群被拦截：`当前群不可用`
- 图库全局禁抽：`该图库不可抽取`
- 当前群不允许抽该图库：`当前群不可抽取该图库`
- 图库不存在：`没有这个图库`
- 图库为空：`图库为空`

### 查询素材信息

1. 引用 bot 发出的消息
2. 发送：`查`

返回内容只包含：

- 添加人 ID
- 添加时间

### 删除素材

1. 管理员引用 bot 发出的消息
2. 发送：`删除`

## 配置项

- `max_image_size_mb`：普通图片的存储上限，默认 `1.0MB`
- `max_gif_size_mb`：GIF 文件大小上限，默认 `10.0MB`
- `max_video_size_mb`：视频文件大小上限，默认 `10.0MB`
- `auto_withdraw_seconds`：抽取后自动撤回时间，默认 `30s`
- `group_access_mode`：群聊访问模式，支持 `off` / `whitelist` / `blacklist`
- `group_access_list`：群聊访问列表
- `gallery_rules`：图库规则，使用 JSON 数组配置
- `napcat_token`：可选，部分部署环境下载 QQ 多媒体文件时可能需要

说明：

- 普通图片会受 `max_image_size_mb` 影响
- GIF 不压缩，受 `max_gif_size_mb` 影响
- 视频受 `max_video_size_mb` 影响，超限时会尝试压缩
- 语音按原样存储，不限制大小

## 图库规则示例

```json
[
  {
    "gallery": "涩图",
    "mode": "disabled",
    "groups": []
  },
  {
    "gallery": "猫猫",
    "mode": "allow_only_groups",
    "groups": ["123456", "234567"]
  },
  {
    "gallery": "表情包",
    "mode": "deny_groups",
    "groups": ["345678"]
  }
]
```

## 判定顺序

1. 如果是群聊，先检查 `group_access_mode` 和 `group_access_list`
2. 群聊允许后，再处理具体命令
3. 只有 `来只xx` / `来个xx` 会继续检查 `gallery_rules`
4. `添加 / 查 / 删除` 不受图库规则影响

## 说明

- 当前实现主要面向 OneBot / NapCat（`aiocqhttp`）场景
- 查询和删除依赖 bot 发出消息时记录的消息 ID，因此请引用插件发出的消息本身
- `添加xx` 只支持图片、GIF、语音和视频；纯文本、图文、文件、转发和仅 reply 消息不会入库
