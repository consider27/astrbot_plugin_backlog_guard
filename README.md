# 堆积熔断（astrbot_plugin_backlog_guard）

群聊机器人「沉默半天，然后一次性把十几条全回一遍」——这个插件治的就是这个。

## 它解决什么问题

当上游模型变慢（中转 502 回落到慢模型、限并发排队、思考型模型憋半天），AstrBot 里会同时挂着
好几条「正在生成回复」的请求。等它们陆续憋出来，群里就会连着刷十几条回复，而且每条都在回答
几分钟前的旧消息。

这个插件在**发送前**做一次检查：

- 同一个会话里同时挂起的回复超过阈值（默认 **10** 条）→ 丢掉旧的那批，只留最新一条（可改成全丢）。
- 单条回复生成超过阈值（默认 **120 秒**）→ 直接不发。

它**不会**取消已经发出去的模型请求（框架没有暴露取消接口），所以省不了 token，但能保住群里的观感。

## 安装

把 `astrbot_plugin_backlog_guard` 目录放进 AstrBot 的 `data/plugins/`，重启服务，
在插件管理里就能看到「堆积熔断」。

```bash
# 目录结构
data/plugins/astrbot_plugin_backlog_guard/
├── main.py
├── metadata.yaml
├── _conf_schema.json
└── README.md
```

## 配置

在 AstrBot 面板 → 插件管理 → 堆积熔断 → 配置里改：

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `enable` | `true` | 总开关 |
| `max_backlog` | `10` | 同一会话最多允许多少条回复同时在生成 |
| `overflow_action` | `drop_old_keep_new` | `drop_old_keep_new`=丢旧的留最新；`drop_all`=连当前这条一起丢，下一条重新开始 |
| `stale_after_seconds` | `120` | 单条回复生成超过多少秒就不发；`0` 关闭该检查 |

## 指令

群里发 `/堆积状态`，会列出当前每个会话挂起了几条回复、最久的一条等了多久，方便判断阈值合不合适。

## 日志

触发时日志长这样：

```
[堆积熔断] 会话 snowluma:GroupMessage:123 待回复 11 条 > 上限 10，丢弃 10 条旧回复（模式=drop_old_keep_new）
[堆积熔断] 抑制一条超额回复: snowluma:GroupMessage:123
[堆积熔断] 回复生成耗时 137s > 120s，已丢弃: snowluma:GroupMessage:123
```

## 阈值怎么调

- 群里消息密、机器人话多：`max_backlog` 调到 6~8，`stale_after_seconds` 调到 60~90。
- 经常用工具（联网搜索、画图）导致正常回复就慢：`stale_after_seconds` 调到 180 甚至 240。
- 只想治「一次性刷屏」不想丢太狠：保持 `drop_old_keep_new`，把 `max_backlog` 设大一点。

## 兼容性

- 需要 AstrBot `>=4.20,<5`（用的是 `on_llm_request` / `on_decorating_result` 两个钩子）。
- 平台无关，aiocqhttp / 官方 QQ / Telegram 都适用；按 `unified_msg_origin` 分会话计数。
- 与「分段回复」「流式输出」共用没问题：拦截发生在 `ResultDecorateStage`，早于发送。

## 已知限制

- 只拦发送，不取消请求：被丢弃的回复照样消耗 token。
- 只按「会话」聚合，不区分谁说的话；一条 @机器人的提问也可能因为前面积压太多而被一起丢掉。
- 插件重启后计数清零（纯内存）。

## License

MIT
