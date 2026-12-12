"""指定表情回应 —— 让 AstrBot 能按用户点名的表情去贴。

提供两个入口：

* **LLM 工具** ``emoji_reaction``：用户说「给我贴个🔞」时由模型调用。
* **命令** ``/贴emoji <表情>``、``/取消emoji <表情>``：不经模型，直接触发，便于排查。

表情的解析规则见 ``resolver.py``：支持表情字符、中文/英文名称、数字 ID 三种写法。
"""

from __future__ import annotations

import json
import re

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.message.components import Reply
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from .resolver import (
    DEFAULT_FACE_CONFIG,
    DEFAULT_PANEL_CONFIG,
    EmojiResolver,
)

#: 「取消」的各种说法，其余一律当成「贴」。
_REMOVE_WORDS = frozenset(
    {"remove", "unset", "cancel", "delete", "false", "0", "取消", "删除", "撤销", "移除"}
)

_CMD_RE = re.compile(r"^\s*[/／!！]?\s*(?:贴emoji|取消emoji)\s*", re.IGNORECASE)


class EmojiReactionPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context, config)
        cfg = config or {}

        self.resolver = EmojiResolver(
            panel_config_path=cfg.get("panel_config_path") or DEFAULT_PANEL_CONFIG,
            face_config_path=cfg.get("face_config_path") or DEFAULT_FACE_CONFIG,
        )
        self.default_action = str(cfg.get("default_action") or "add").strip().lower()

        try:
            self.resolver.load()
        except Exception as exc:  # noqa: BLE001 - 表加载失败也要让插件起来
            self.logger.error("表情表加载异常: %s", exc)

        stats = self.resolver.stats
        if self.resolver.loaded:
            self.logger.info(
                "表情表就绪: 小黄脸 %d 个 / emoji %d 个 / 名称 %d 条",
                stats["type1"],
                stats["type2"],
                stats["names"],
            )
        else:
            self.logger.warning("表情表为空，只能靠表情字符直传码点。%s", stats["error"])

    # ------------------------------------------------------------ 公共逻辑

    def _target_message_id(self, event: AstrMessageEvent, message_id: str | None) -> str:
        """决定贴到哪条消息上。"""
        explicit = (message_id or "").strip()
        if explicit:
            return explicit

        # 用户回复了某条消息 -> 贴到被回复的那条
        try:
            chain = event.get_messages()
        except Exception:  # noqa: BLE001
            chain = []
        for seg in chain or []:
            if isinstance(seg, Reply):
                rid = getattr(seg, "id", None)
                if rid:
                    return str(rid)

        return str(event.message_obj.message_id)

    @staticmethod
    def _judge(resp: object) -> tuple[bool, str]:
        """判断协议端返回是否真的成功。

        NapCat 的 ``set_msg_emoji_like`` 即使业务失败也返回 ``retcode: 0``，
        真正的结果码在被成功调用的 ``data.result`` 里（0 成功，非 0 失败），
        所以不能只看 retcode / 有没有抛异常。
        """
        if not isinstance(resp, dict):
            return True, ""

        if resp.get("status") == "failed":
            return False, str(resp.get("message") or resp.get("wording") or "status=failed")
        retcode = resp.get("retcode")
        if retcode not in (None, 0, "0"):
            return False, str(resp.get("message") or resp.get("wording") or f"retcode={retcode}")

        data = resp.get("data") if isinstance(resp.get("data"), dict) else resp
        raw_code = data.get("result")
        if raw_code is None:
            return True, ""
        try:
            code = int(raw_code)
        except (TypeError, ValueError):
            return True, ""
        if code == 0:
            return True, ""
        return False, str(data.get("errMsg") or f"result={code}")

    async def _apply(
        self,
        event: AstrMessageEvent,
        emoji: str,
        message_id: str | None = None,
        action: str | None = None,
    ) -> dict:
        """解析并执行一次表情回应，返回结构化结果。"""
        verb = str(action or self.default_action or "add").strip().lower()
        set_flag = verb not in _REMOVE_WORDS

        out: dict = {
            "input": emoji,
            "action": "remove" if not set_flag else "add",
        }

        resolved = self.resolver.resolve(emoji)
        out.update(resolved.as_dict())
        if not resolved.ok or resolved.candidate is None:
            out["success"] = False
            out["error"] = resolved.reason
            return out

        cand = resolved.candidate
        out["emoji_id"] = cand.emoji_id
        out["emoji_type"] = cand.emoji_type

        if not isinstance(event, AiocqhttpMessageEvent):
            out["success"] = False
            out["error"] = "当前平台不是 QQ(aiocqhttp)，无法调用表情回应接口。"
            return out

        # 实测结论：QQ 私聊不支持贴表情，协议端只会回一个语义模糊的
        # 65011「操作失败」。这里提前拦掉，免得把用户引向错误方向。
        try:
            if event.is_private_chat():
                out["success"] = False
                out["error"] = "QQ 私聊不支持贴表情，请在群聊里使用。"
                return out
        except Exception:  # noqa: BLE001 - 判断失败就继续往下走
            pass

        target = self._target_message_id(event, message_id)
        out["message_id"] = target

        try:
            resp = await event.bot.call_action(
                "set_msg_emoji_like",
                message_id=target,
                emoji_id=str(cand.emoji_id),
                set=set_flag,
            )
        except Exception as exc:  # noqa: BLE001 - 协议端异常要如实回给调用方
            self.logger.warning(
                "贴表情调用失败 msg=%s emoji=%s: %s", target, cand.emoji_id, exc
            )
            out["success"] = False
            out["error"] = f"调用协议端异常: {exc}"
            return out

        ok, err = self._judge(resp)
        out["success"] = ok
        out["response"] = resp
        if not ok:
            out["error"] = err
            self.logger.warning(
                "贴表情被拒 msg=%s emoji=%s type=%s: %s",
                target,
                cand.emoji_id,
                cand.emoji_type,
                err,
            )
        else:
            self.logger.info(
                "贴表情成功 msg=%s %s", target, cand.describe()
            )
        return out

    # ------------------------------------------------------------ LLM 工具

    @filter.llm_tool(name="emoji_reaction")
    async def emoji_reaction(
        self,
        event: AstrMessageEvent,
        emoji: str,
        message_id: str = "",
        action: str = "add",
    ) -> str:
        """给 QQ 消息贴一个表情回应（俗称「贴表情」），或取消已经贴上的表情回应。

        当用户说「贴个表情」「给这条消息贴个 X」「帮我贴个🔞」「把刚才那个表情取消」时调用本工具。
        emoji 支持三种写法：表情字符本身（如 🔞、㊗️、❔）、中文或英文名称（如 赞、问号、thumbup）、数字 ID（如 76、128286）。
        本工具会先把 emoji 解析成 QQ 的数值 ID 再调用协议端，返回值里带有解析依据，可据此核对贴的是不是同一个表情。
        只有返回 JSON 中的 success 为 true 才代表贴表情成功；为 false 时 error 字段说明原因，应如实告知用户失败而不是宣称已贴上。

        Args:
            emoji(string): 要贴的表情。可以给表情字符（如 🔞）、名称（如 赞、问号、thumbup）或数字 ID（如 76、128286）。
            message_id(string): 目标消息 ID。留空表示贴到当前这条消息；若当前消息本身是回复某条消息，则贴到被回复的那条。
            action(string): add 表示贴表情（默认），remove 表示取消该表情回应。
        """
        detail = await self._apply(event, emoji, message_id, action)
        return json.dumps(detail, ensure_ascii=False, default=str)

    # ------------------------------------------------------------ 命令入口

    def _split_command_args(self, event: AstrMessageEvent) -> tuple[str, str]:
        """从命令原文里切出「表情」和可选的「消息 ID」。"""
        text = _CMD_RE.sub("", (event.message_str or "").strip(), count=1).strip()
        if not text:
            return "", ""
        parts = text.split()
        if len(parts) >= 2 and parts[-1].isascii() and parts[-1].isdigit() and len(parts[-1]) >= 5:
            return " ".join(parts[:-1]), parts[-1]
        return text, ""

    async def _run_command(self, event: AstrMessageEvent, action: str) -> str:
        emoji, message_id = self._split_command_args(event)
        if not emoji:
            usage = (
                "用法：/贴emoji <表情> [消息ID]\n"
                "表情可写：🔞 这样的字符、赞 这样的名称、76 这样的数字 ID"
            )
            return usage

        detail = await self._apply(event, emoji, message_id, action)
        if detail.get("success"):
            verb = "已取消" if detail.get("action") == "remove" else "已贴上"
            return f"{verb} {detail.get('matched') or detail.get('emoji_id')}（消息 {detail.get('message_id')}）"

        return (
            f"操作失败：{detail.get('error') or '未知原因'}\n"
            f"解析输入={detail.get('input')!r} emoji_id={detail.get('emoji_id')} "
            f"type={detail.get('emoji_type')}"
        )

    @filter.command("贴emoji")
    async def cmd_emoji_add(self, event: AstrMessageEvent):
        """贴emoji <表情> [消息ID] —— 贴一个指定表情"""
        return event.plain_result(await self._run_command(event, "add"))

    @filter.command("取消emoji")
    async def cmd_emoji_remove(self, event: AstrMessageEvent):
        """取消emoji <表情> [消息ID] —— 取消指定的表情回应"""
        return event.plain_result(await self._run_command(event, "remove"))

    async def terminate(self):
        """插件卸载时的清理钩子。"""
        self.logger.info("指定表情回应插件已卸载")
