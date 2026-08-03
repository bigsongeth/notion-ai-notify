# notion-ai-notify

给 macOS 上的 Notion AI 回复加一个完成提醒。

Notion 的 AI 快速对话（`Cmd+Shift+J`）生成完是**完全静默**的——没声音、没横幅、什么都没有。
问完一个问题切去干别的，你只能不停切回来看好了没。

这是一个 launchd 常驻小程序，会在回复流式生成结束的那一刻弹出系统通知。

**关掉 AI 面板之后照样有效。** Notion 会在后台继续生成，而这恰恰是最需要提醒的场景——
也恰恰是所有「盯窗口」的方案都做不到的场景。

[English](README.md)

---

## 安装

```bash
git clone https://github.com/bigsongeth/notion-ai-notify.git
cd notion-ai-notify
./install.sh
```

没有额外依赖，macOS 自带的就够。`install.sh` 会注册一个开机自启的 launchd 服务，
进程挂了会自动拉起。

第一次弹通知时，macOS 可能会问你要不要允许 `terminal-notifier`（没装的话是
`Script Editor`）发通知——**必须允许，否则你永远看不到任何提醒**。

```bash
./uninstall.sh   # 卸载
```

## 原理

Notion 把 AI 对话状态全放在**服务端**，本地什么都不留。下面这些路都实际验证过，全是死路：

| 你以为能找到的地方 | 实际情况 |
|---|---|
| `~/Library/Logs/Notion/*.log` | 只有性能遥测，没有 AI 请求的生命周期 |
| `notion.db` 的 `thread` / `thread_message` 表 | **恒为 0 行** |
| 生成期间 `notion.db` 的 `records` 新增行 | 确实有新增，但 `record_value` 只是 `{"role":"editor"}`，权限占位而已，不是内容 |
| 辅助功能 API | 只在窗口开着时有用，后台生成完全抓瞎 |

所以「回复正在生成」在本地唯一的痕迹就是**网络流量**。模型吐字期间，Notion 的连接上会有
一股稳定的下行流，生成一结束立刻停。这个「停」就是通知的触发点。

### 判定规则

| 阶段 | 条件 |
|---|---|
| 进入「生成中」 | 下行连续 `streak_enter` 秒每秒超过 `flow_min_bytes` |
| 判定「已完成」 | 下行连续 `idle_seconds` 秒低于该阈值 |

两个关键设计，都是踩坑踩出来的：

**1. 只看下行。** 你在 Notion 里编辑页面是上行为主，所以正常编辑天然不会误报。

**2. 同步突发不能算生成。** Notion 的消息同步通道（`msgstore-*`）会在你**把问题发出去的
那一瞬间**产生几十 KB 的突发。早期版本把它当成「回复完成」，于是 AI 一个字还没写就弹了
通知。真正的信号不是尖峰，而是**平台期**：`app.notion.com` 上稳定 4-7 KB/s 持续几十秒。
要求「连续多秒」才是区分两者的关键——同步突发只持续 1-3 秒。

### 两个后端

自动选择，也可以在 `config.json` 里用 `backend` 强制指定。

| 后端 | 依赖 | 说明 |
|---|---|---|
| `clash` | 运行中的 Clash/mihomo（unix socket） | **更精准**。能看到每条连接的独立数据，可以把 `app.notion.com` 和同步通道分开。检测到 socket 就自动用它 |
| `nettop` | 无——`nettop(1)` 是 macOS 自带的 | **人人可用**。只有进程级粒度，同步流量混在一起，所以阈值要设高一些 |

> **想复用这个思路的话，这个坑一定要知道**：`nettop` 必须接**伪终端（pty）**，不能接管道。
> 接管道时它的输出是块缓冲的，大约 9 秒的采样会攒成一个尖峰一次性到达，中间全是空白——
> 这会悄无声息地摧毁任何基于「连续 N 秒」的判据，因为大部分秒读到 0，看起来就像流已经结束了。
> `-L` 参数在终端下也照样输出 CSV，所以用 pty 没有任何代价。

## 调参

把 `config.example.json` 复制成 `config.json` 改，然后重启：

```bash
launchctl kickstart -k gui/$(id -u)/com.notion-ai-notify
```

- **短回复收不到通知**：只有两个字的回复流式时间不足 `streak_enter` 秒，够不着门槛。
  想接住就把 `streak_enter` 调到 3，代价是误报变多。**默认值刻意选择「宁可漏掉短回复，
  也不要无谓打扰」**。
- **误报太多**：调大 `streak_enter`，或调高 `*_flow_min_bytes`。
- 所有配置项都能用环境变量覆盖：`NOTION_AI_NOTIFY_STREAK_ENTER=3`。

## 健康自检

最危险的故障不是崩溃，而是**静默失明**——数据源坏了，你收不到通知也看不到报错，只会以为
AI 今天特别慢。所以它每 10 分钟自检一次，出问题会用**不同的提示音**告警（告警是低沉的
`Basso`，正常通知是清脆的 `Glass`）：

- 数据源连续 30 秒读不到
- Clash 的 socket 文件消失了（Clash 重启过？）
- **Notion 在运行，但 30 分钟没看到它的任何流量**——用 clash 后端时，这通常意味着 Notion
  不走代理了

```bash
cat logs/state.json      # 健康状态、当前后端、累计检测次数
tail -f logs/watcher.log
```

调试模式会记录每一秒的采样值，重新标定阈值时很有用：

```bash
NOTION_AI_NOTIFY_DEBUG=1 /usr/bin/python3 notion_ai_notify.py
```

## 已知局限

- **通知不带内容**，只告诉你「好了」。要带内容就得解密流量（mitmproxy + 装信任证书），
  侵入性和工程量都大一个量级。
- **极短回复会漏报**（见调参）。
- **并发分不清**：同时问两个问题只会通知一次。
- **未测场景**：加载超大页面、上传大附件可能产生持续下行，形态上像生成。
- 仅支持 macOS。

## 实测数据

clash 后端，默认阈值，真实对话：

```
回复 A   约 12s / 约 590KB   → 通知 ✅
回复 B   约  9s / 约 360KB   → 通知 ✅
回复 C   约 14s / 约 680KB   → 通知 ✅

同期 11 次同步突发噪音  → 全部正确忽略 ✅
1 次漏报：两个字的回复，流式不足 5 秒
```

生成期间 `app.notion.com` 会在整个回复过程中稳定保持 3-15 KB/s，而同步突发虽然峰值很高，
但只持续 1-3 秒。「连续 N 秒」这条判据吃的就是这个差别。

`nettop` 后端能正确读到流量，但标定用的对话样本比 clash 后端少得多。如果你用这个后端，
预期需要自己调 `nettop_flow_min_bytes`——欢迎开 issue 告诉我你调到了多少。

## License

MIT
