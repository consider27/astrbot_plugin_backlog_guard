# astrbot_plugin_backlog_guard
#
# 堆积熔断（Backlog Fuse）
# 目的：群里消息攒一堆、LLM 又慢的时候，机器人不会“沉默很久然后一次性把十几条全回一遍”。
#   1) on_llm_request 记录每一次真正要出回复的生成请求（同一个 event 只记一次）。
#   2) 同一会话里同时挂起的回复数超过 max_backlog 时，把堆积的旧请求标记为丢弃。
#   3) on_decorating_result 在“发送前”检查：被标记丢弃的、或者生成耗时超过
#      stale_after_seconds 的回复，直接 stop_event() 不发出去。
#
# 说明：这里只能丢弃“回复”，不能取消已经发出去的 LLM 请求（框架没暴露取消接口），
#       所以被丢弃的那几条仍然会消耗 token，但不会把十几条回复一起甩到群里。

import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star

DROP_FLAG = "_backlog_guard_drop"


class _Entry:
    __slots__ = ("started", "event")

    def __init__(self, started: float, event: AstrMessageEvent):
        self.started = started
        self.event = event


class BacklogGuard(Star):
    """群聊堆积熔断插件"""

    def __init__(self, context: Context, config: dict):
        super().__init__(context)
        self.config = config
        self._reload_config()
        # umo -> {event_key: _Entry}
        self._pending: dict[str, dict[str, _Entry]] = {}
        logger.info(
            "[堆积熔断] 已加载：max_backlog=%s overflow=%s stale_after=%ss enable=%s",
            self.max_backlog,
            self.overflow_action,
            self.stale_after,
            self.enable,
        )

    # ------------------------------------------------------------------
    # 配置
    # ------------------------------------------------------------------
    def _reload_config(self) -> None:
        cfg = self.config or {}
        self.enable = bool(cfg.get("enable", True))
        try:
            self.max_backlog = max(1, int(cfg.get("max_backlog", 10)))
        except (TypeError, ValueError):
            self.max_backlog = 10
        action = str(cfg.get("overflow_action", "drop_old_keep_new")).strip()
        if action not in ("drop_old_keep_new", "drop_all"):
            action = "drop_old_keep_new"
        self.overflow_action = action
        try:
            self.stale_after = float(cfg.get("stale_after_seconds", 120))
        except (TypeError, ValueError):
            self.stale_after = 120.0
        if self.stale_after < 0:
            self.stale_after = 0.0

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    @staticmethod
    def _event_key(event: AstrMessageEvent) -> str:
        try:
            obj = getattr(event, "message_obj", None)
            mid = getattr(obj, "message_id", None) if obj is not None else None
            if mid:
                return str(mid)
        except Exception:
            pass
        return "obj:%s" % id(event)

    @staticmethod
    def _umo(event: AstrMessageEvent) -> str:
        try:
            return str(event.unified_msg_origin)
        except Exception:
            return "unknown"

    def _prune(self, umo: str, now: float) -> None:
        """清理长期没有任何回声的条目，防止字典无限增长。"""
        bucket = self._pending.get(umo)
        if not bucket:
            if umo in self._pending:
                self._pending.pop(umo, None)
            return
        ttl = max(self.stale_after * 3, 300.0)
        for k in [k for k, e in bucket.items() if now - e.started > ttl]:
            bucket.pop(k, None)
        if not bucket:
            self._pending.pop(umo, None)

    # ------------------------------------------------------------------
    # 钩子：LLM 请求发起时登记（只有真要出回复的才登记）
    # ------------------------------------------------------------------
    @filter.on_llm_request()
    async def register_and_check(self, event: AstrMessageEvent, *args, **kwargs) -> None:
        if not self.enable:
            return
        try:
            umo = self._umo(event)
            key = self._event_key(event)
            now = time.monotonic()
            self._prune(umo, now)

            bucket = self._pending.setdefault(umo, {})
            entry = bucket.get(key)
            if entry is not None:
                # 同一个 event 的多轮工具调用，只算一次
                entry.started = entry.started
                return

            bucket[key] = _Entry(now, event)
            if len(bucket) <= self.max_backlog:
                return

            # 超限：决定丢谁
            items = list(bucket.items())
            if self.overflow_action == "drop_all":
                victims = items
                bucket.clear()
            else:
                items.sort(key=lambda kv: kv[1].started)
                victims = [(k, e) for k, e in items if k != key]
                for k, _ in victims:
                    bucket.pop(k, None)
                # 当前这条保留，刷新计时，避免它自己也被超时干掉
                if key in bucket:
                    bucket[key].started = now

            for _, victim in victims:
                try:
                    victim.event.set_extra(DROP_FLAG, True)
                except Exception:
                    pass

            logger.warning(
                "[堆积熔断] 会话 %s 待回复 %d 条 > 上限 %d，丢弃 %d 条旧回复（模式=%s）",
                umo,
                len(items),
                self.max_backlog,
                len(victims),
                self.overflow_action,
            )
        except Exception as e:  # 熔断插件绝不能拖垮主流程
            logger.error("[堆积熔断] 登记阶段异常: %s", e)

    # ------------------------------------------------------------------
    # 钩子：发送前拦截
    # ------------------------------------------------------------------
    @filter.on_decorating_result()
    async def before_send(self, event: AstrMessageEvent) -> None:
        if not self.enable:
            return
        try:
            umo = self._umo(event)
            key = self._event_key(event)
            now = time.monotonic()

            bucket = self._pending.get(umo)
            entry = None
            if bucket:
                entry = bucket.pop(key, None)
                if not bucket:
                    self._pending.pop(umo, None)

            if event.get_extra(DROP_FLAG):
                event.stop_event()
                logger.info("[堆积熔断] 抑制一条超额回复: %s", umo)
                return

            if entry is not None and self.stale_after > 0:
                age = now - entry.started
                if age > self.stale_after:
                    event.stop_event()
                    logger.warning(
                        "[堆积熔断] 回复生成耗时 %.0fs > %.0fs，已丢弃: %s",
                        age,
                        self.stale_after,
                        umo,
                    )
        except Exception as e:
            logger.error("[堆积熔断] 发送前检查异常: %s", e)

    # ------------------------------------------------------------------
    # 指令：查看当前堆积情况
    # ------------------------------------------------------------------
    @filter.command("堆积状态")
    async def show_status(self, event: AstrMessageEvent):
        """查看当前各会话挂起的回复数"""
        try:
            self._reload_config()
            now = time.monotonic()
            lines = [
                "[堆积熔断] 上限=%d 模式=%s 超时=%ss"
                % (self.max_backlog, self.overflow_action, int(self.stale_after))
            ]
            if not self._pending:
                lines.append("当前没有挂起的回复")
            for umo, bucket in self._pending.items():
                ages = sorted(now - e.started for e in bucket.values())
                lines.append(
                    "%s: %d 条待回复，最久 %.0fs"
                    % (umo, len(bucket), ages[-1] if ages else 0)
                )
            yield event.plain_result("\n".join(lines))
        except Exception as e:
            yield event.plain_result("[堆积熔断] 查询失败: %s" % e)
