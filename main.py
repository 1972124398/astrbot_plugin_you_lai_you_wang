"""有来有往 — let the current persona decide whether to keep talking."""

import asyncio
import json
import random
import time
from dataclasses import dataclass
from weakref import WeakValueDictionary

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, ResultContentType, filter
from astrbot.api.platform import MessageType
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.astr_main_agent_resources import CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT
from astrbot.core.star.session_llm_manager import SessionServiceManager
from astrbot.core.star.session_plugin_manager import SessionPluginManager
from astrbot.core.utils.session_lock import session_lock_manager

from .interop import Companions

NAME = "astrbot_plugin_you_lai_you_wang"
TURN = NAME + ".turn"
NORMAL_CHAT = NAME + ".normal_chat"
FOLLOW_UP = """现在没有新的用户消息。你正在接着刚才那段真实交流，是否继续开口由你决定。
根据自己的人格、当下的相处气氛和已经说过的话，判断此刻有没有真的想说的新内容。
如果想开口，只输出你会发给对方的话，用你平时的语气。你刚才的发言对方已经看到了，不用再说一遍，也不要把自己的话当成对方的新消息。
如果交流已经自然结束、对方需要留出回应的空间，或者你没有什么想说，只输出 WAIT。"""


@dataclass(frozen=True)
class Pacing:
    max_wait_seconds: int = 300
    max_follow_ups: int = 3
    min_gap_seconds: int = 12

    @classmethod
    def from_config(cls, config: AstrBotConfig):
        values = config.get("pacing", {})
        return cls(
            max_wait_seconds=max(
                5, min(1800, values.get("max_wait_seconds", cls.max_wait_seconds))
            ),
            max_follow_ups=max(
                0, min(10, values.get("max_follow_ups", cls.max_follow_ups))
            ),
            min_gap_seconds=max(
                1, min(120, values.get("min_gap_seconds", cls.min_gap_seconds))
            ),
        )

    def wait_range(
        self, time_left: float, sent_count: int
    ) -> tuple[float, float] | None:
        # Leave part of the window for inference and spread candidate times across it.
        available = time_left * 0.8
        if available < self.min_gap_seconds:
            return None
        latest = max(
            self.min_gap_seconds, available / (self.max_follow_ups - sent_count)
        )
        return self.min_gap_seconds, latest


@dataclass
class Turn:
    origin: str
    channel: tuple[str, str]
    cid: str
    persona_id: str | None
    sender: str
    ready: bool = False
    task: asyncio.Task | None = None
    sending: bool = False


def human_message(event: AstrMessageEvent) -> bool:
    envelope = event.get_extra("w1_event")
    return (
        event.get_sender_id() != event.get_self_id()
        and not event.is_button_interaction()
        and not str(event.message_obj.message_id).startswith(
            ("proactive:", "codex-job:", "codex-report:")
        )
        and not any(
            event.get_extra(key)
            for key in (
                "codex_bridge",
                "daily_routine",
                "play_together",
                "self_amusement",
            )
        )
        and not (
            isinstance(envelope, dict) and envelope.get("is_user_message") is False
        )
    )


def channel_of(event: AstrMessageEvent) -> tuple[str, str]:
    if event.get_message_type() == MessageType.GROUP_MESSAGE:
        return event.get_platform_id(), event.get_group_id() or event.unified_msg_origin
    return "", event.unified_msg_origin


class PendingChat(filter.CustomFilter):
    turns: WeakValueDictionary[tuple[str, str], Turn] = WeakValueDictionary()

    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        return channel_of(event) in self.turns and human_message(event)


def recent_dialogue(history: list[dict]) -> list[dict]:
    messages, task_report = [], False
    for item in history:
        role = item.get("role")
        if (
            role not in ("user", "assistant")
            or item.get("_no_save")
            or item.get("tool_calls")
        ):
            continue
        content = item.get("content")
        if isinstance(content, list):
            content = "\n".join(
                part.get("text", "")
                for part in content
                if part.get("type") == "text" and not part.get("_no_save")
            )
        if not isinstance(content, str) or not content.strip():
            continue
        if role == "user":
            task_report = (
                "<codex_task_event>" in content or "【Codex 桥接后台事件" in content
            )
        if not task_report:
            messages.append({"role": role, "content": content[-1500:]})
    return messages[-12:]


class YouLaiYouWang(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self.pacing = Pacing.from_config(config)
        self.turns = PendingChat.turns
        self.tasks: dict[asyncio.Task, Turn] = {}
        self.companions = Companions(context, config)
        self.closing = False

    def allowed(self, origin: str) -> bool:
        if (
            self.closing
            or not self.config.get("enabled", True)
            or not self.pacing.max_follow_ups
        ):
            return False
        message_type = origin.split(":", 2)[1]
        if message_type == MessageType.FRIEND_MESSAGE.value:
            return self.config.get("private_chats", True)
        return (
            message_type == MessageType.GROUP_MESSAGE.value
            and origin in self.config.get("group_targets", [])
        )

    def cancel_turn(self, channel):
        turn = self.turns.pop(channel, None)
        if turn and turn.task and not turn.sending:
            turn.task.cancel()

    @filter.custom_filter(PendingChat)
    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE,
        priority=12000,
    )
    async def human_activity(self, event: AstrMessageEvent):
        self.cancel_turn(channel_of(event))

    @filter.on_waiting_llm_request(priority=12000)
    async def mark_normal_chat(self, event: AstrMessageEvent):
        # The local runner fills provider_request later even for regular chat.
        if event.get_extra("provider_request") is None and human_message(event):
            event.set_extra(NORMAL_CHAT, True)

    @filter.on_llm_request(priority=-1200)
    async def mark_turn(self, event: AstrMessageEvent, request: ProviderRequest):
        origin = event.unified_msg_origin
        if (
            not self.allowed(origin)
            or not event.platform_meta.support_proactive_message
            or not request.conversation
            or not event.get_extra(NORMAL_CHAT)
            or not await SessionPluginManager.is_plugin_enabled_for_session(
                origin, NAME
            )
        ):
            return
        channel = channel_of(event)
        self.cancel_turn(channel)
        turn = Turn(
            origin,
            channel,
            request.conversation.cid,
            event.get_extra("_trace_persona_id"),
            event.get_sender_id(),
        )
        self.turns[channel] = turn
        event.set_extra(TURN, turn)

    @filter.on_agent_done(priority=-1200)
    async def mark_reply(
        self, event: AstrMessageEvent, _run_context, response: LLMResponse | None
    ):
        if turn := event.get_extra(TURN):
            turn.ready = bool(
                response
                and response.role == "assistant"
                and response.completion_text.strip()
                and not response.tools_call_name
                and not event.is_stopped()
                and not event.get_extra("agent_stop_requested")
            )

    @filter.after_message_sent(priority=-1200)
    async def reply_sent(self, event: AstrMessageEvent):
        self.schedule(event, ResultContentType.LLM_RESULT)

    @filter.on_decorating_result(priority=-1200)
    async def stream_finished(self, event: AstrMessageEvent):
        # AstrBot has already delivered native streams at STREAMING_FINISH.
        self.schedule(event, ResultContentType.STREAMING_FINISH)

    def schedule(self, event, result_type):
        turn = event.get_extra(TURN)
        result = event.get_result()
        if (
            not turn
            or not turn.ready
            or turn.task
            or not self.current(turn)
            or event.get_extra("agent_user_aborted")
            or not result
            or result.result_content_type != result_type
            or not result.get_plain_text().strip()
            or not event._has_send_oper
        ):
            return
        opened = time.time()
        deadline = asyncio.get_running_loop().time() + self.pacing.max_wait_seconds
        turn.task = asyncio.create_task(self.continue_chat(turn, opened, deadline))
        self.tasks[turn.task] = turn
        turn.task.add_done_callback(self.tasks.pop)

    def current(self, turn):
        return self.turns.get(turn.channel) is turn and self.allowed(turn.origin)

    async def session_view(self, turn):
        origin = turn.origin
        if not self.current(turn):
            return None
        config = self.context.get_config(umo=origin)
        provider_settings = config.get("provider_settings", {})
        plugin_set = config.get("plugin_set", ["*"])
        if (
            not ("*" in plugin_set or NAME in plugin_set)
            or not provider_settings.get("enable", True)
            or not await SessionPluginManager.is_plugin_enabled_for_session(
                origin, NAME
            )
            or not await SessionServiceManager.is_session_enabled(origin)
            or not await SessionServiceManager.is_llm_enabled_for_session(origin)
        ):
            return None

        manager = self.context.conversation_manager
        if await manager.get_curr_conversation_id(origin) != turn.cid:
            return None
        conversation = await manager.get_conversation(origin, turn.cid)
        platform = self.context.get_platform_inst(origin.split(":", 1)[0])
        if (
            not conversation
            or not platform
            or not platform.meta().support_proactive_message
        ):
            return None

        (
            persona_id,
            persona,
            _,
            special,
        ) = await self.context.persona_manager.resolve_selected_persona(
            umo=origin,
            conversation_persona_id=conversation.persona_id,
            platform_name=platform.meta().name,
            provider_settings=provider_settings,
        )
        if persona_id != turn.persona_id:
            return None
        prompt = (
            CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT
            if special
            else (persona or {}).get("prompt", "")
        )
        return conversation.history or "[]", prompt

    async def continue_chat(self, turn, quiet_since, deadline):
        loop = asyncio.get_running_loop()
        try:
            for sent_count in range(self.pacing.max_follow_ups):
                wait_range = self.pacing.wait_range(deadline - loop.time(), sent_count)
                if not self.current(turn) or wait_range is None:
                    break
                await asyncio.sleep(random.uniform(*wait_range))
                sent_at = await self.consider_reply(
                    turn, quiet_since, deadline, sent_count
                )
                if sent_at is None:
                    break
                quiet_since = sent_at
        except TimeoutError:
            pass
        except Exception as error:
            logger.warning(f"有来有往本次续聊未能完成：{error}")
        finally:
            if self.turns.get(turn.channel) is turn:
                self.turns.pop(turn.channel, None)

    async def consider_reply(
        self, turn, quiet_since, deadline, sent_count
    ) -> float | None:
        origin = turn.origin
        loop = asyncio.get_running_loop()
        lease = None
        try:
            async with asyncio.timeout_at(deadline) as window:
                async with session_lock_manager.acquire_lock(origin):
                    view = await self.session_view(turn)
                if not view or not self.current(turn):
                    return
                history, persona = view
                messages = json.loads(history)
                dialogue = recent_dialogue(messages)
                if not dialogue or dialogue[-1]["role"] != "assistant":
                    return

                peers = await self.companions.peers(origin)
                lease = self.companions.claim(
                    peers, origin, quiet_since, deadline - loop.time()
                )
                if lease is False or not self.current(turn):
                    return
                background = self.companions.background(
                    peers, origin, turn.persona_id, turn.sender
                )
                elapsed = max(0, round(time.time() - quiet_since))
                prompt = f"聊天暂歇了约 {elapsed} 秒。"
                if sent_count:
                    prompt += f"在正常回复之后，你已经主动接话 {sent_count} 次，对方还没发新消息。"
                if background:
                    prompt += "\n与刚才这段聊天有关时，可参考以下背景：\n" + json.dumps(
                        background, ensure_ascii=False
                    )
                provider = await self.context.get_current_chat_provider_id(origin)
                if not self.current(turn):
                    return
                response = await self.context.llm_generate(
                    chat_provider_id=provider,
                    system_prompt=f"{persona}\n\n{FOLLOW_UP}".strip(),
                    contexts=dialogue,
                    prompt=prompt,
                )
                text = response.completion_text.strip()
                if (
                    response.role != "assistant"
                    or not text
                    or text.strip("`'\"。.!！").upper() == "WAIT"
                ):
                    return

                async with session_lock_manager.acquire_lock(origin):
                    if await self.session_view(turn) != view or not self.current(turn):
                        return
                    if not self.companions.current(lease, peers, origin):
                        return
                    if loop.time() >= deadline:
                        return
                    # Finish delivery and history together if someone writes while the adapter is sending.
                    window.reschedule(None)
                    turn.sending = True
                    if await self.context.send_message(
                        origin, MessageChain().message(text)
                    ):
                        sent_at = self.companions.sent(
                            lease, peers, origin, text, turn.persona_id
                        )
                        messages.append({"role": "assistant", "content": text})
                        await self.context.conversation_manager.update_conversation(
                            origin, turn.cid, history=messages
                        )
                        return sent_at
                return None
        finally:
            turn.sending = False
            self.companions.release(lease)

    async def terminate(self):
        self.closing = True
        tasks = list(self.tasks.items())
        for task, turn in tasks:
            if not turn.sending:
                task.cancel()
        await asyncio.gather(*(task for task, _ in tasks), return_exceptions=True)
        self.turns.clear()
