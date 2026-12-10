"""有来有往 — let the current persona decide whether to keep talking."""

import asyncio
import json
import random
import re
import sys
import time
from copy import deepcopy
from dataclasses import dataclass
from weakref import WeakValueDictionary

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, ResultContentType, filter
from astrbot.api.platform import MessageType
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.utils.session_lock import session_lock_manager

from .delivery import send_follow_up
from .interop import Companions, SessionPluginManager

try:
    from astrbot.core.astr_agent_runtime.main_agent.persona import CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT
except ModuleNotFoundError:
    from astrbot.core.astr_main_agent_resources import CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT

try:
    from astrbot.core.star.session_llm_manager import SessionServiceManager
except ModuleNotFoundError:
    SessionServiceManager = None

NAME = "astrbot_plugin_you_lai_you_wang"
TURN = NAME + ".turn"
NORMAL_CHAT = NAME + ".normal_chat"
FOLLOW_UP = (
    "【续聊】对方还没有发新消息。只有这一轮确实还有值得自然补上的内容时才开口，"
    "例如漏掉的重点、顺着原话冒出的一点新联想。已经说清或该等对方接话时只输出 WAIT。"
    "不要重复上一条或催人回复。"
)
MERGE_NOTES = re.compile(r"\[reply_merge:thought:([0-9a-f]{8})\]\n.*?\n\[/reply_merge:thought:\1\]", re.DOTALL)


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
        self, elapsed: float, since_request: float
    ) -> tuple[float, float] | None:
        earliest = max(0.0, self.min_gap_seconds - elapsed)
        remaining = self.max_wait_seconds - elapsed
        if remaining <= earliest:
            return None
        # Leave time to generate, and approach the previous request's cache window when possible.
        cache_left = self.max_wait_seconds - since_request
        latest = max(earliest, min(remaining * 0.8, cache_left * 0.95))
        return earliest, latest


@dataclass
class Turn:
    origin: str
    channel: tuple[str, str]
    cid: str
    persona_id: str | None
    use_default_prompt: bool
    last_request: float
    provider_id: str = ""
    model: str = ""
    task: asyncio.Task | None = None
    committing: bool = False
    merged_human: str = ""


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
        channel = channel_of(event)
        if channel in self.turns and human_message(event):
            self.cancel(channel)
        # Activating a listener here would also wake unaddressed group messages.
        return False

    @classmethod
    def cancel(cls, channel):
        turn = cls.turns.pop(channel, None)
        if turn and turn.task and not turn.committing:
            turn.task.cancel()


def recent_dialogue(history: list[dict], follow_ups_sent: int) -> list[dict]:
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
                if isinstance(part, dict) and part.get("type") == "text" and not part.get("_no_save")
            )
        if not isinstance(content, str) or not content.strip():
            continue
        if role == "user":
            content = MERGE_NOTES.sub("", content).strip()
            task_report = (
                "<codex_task_event>" in content or "【Codex 桥接后台事件" in content
            )
        if not task_report:
            messages.append({"role": role, "content": content})
    # Keep the same dialogue prefix as this sequence gains new assistant messages.
    return messages[-(12 + follow_ups_sent) :]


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

    @filter.custom_filter(PendingChat)
    @filter.event_message_type(
        filter.EventMessageType.PRIVATE_MESSAGE | filter.EventMessageType.GROUP_MESSAGE,
        priority=12000,
    )
    async def human_activity(self, event: AstrMessageEvent):
        """PendingChat observes activity during wake filtering."""

    @filter.on_waiting_llm_request(priority=12000)
    async def mark_normal_chat(self, event: AstrMessageEvent):
        # The local runner fills provider_request later even for regular chat.
        if event.get_extra("provider_request") is None and human_message(event):
            event.set_extra(NORMAL_CHAT, True)

    async def session_enabled(self, origin):
        config = self.context.get_config(umo=origin)
        plugins = config.get("plugin_set", ["*"])
        if (not ("*" in plugins or NAME in plugins) or NAME in config.get("disabled_plugins", [])
                or not config.get("provider_settings", {}).get("enable", True)):
            return False
        blocked = config.get("platform_settings", {}).get("id_blacklist") or []
        channel = origin.split(":", 2)[-1]
        if origin in blocked or channel in blocked:
            return False
        if SessionPluginManager is not None and not await SessionPluginManager.is_plugin_enabled_for_session(origin, NAME):
            return False
        return SessionServiceManager is None or (
            await SessionServiceManager.is_session_enabled(origin)
            and await SessionServiceManager.is_llm_enabled_for_session(origin)
        )

    @filter.on_llm_request(priority=-1200)
    async def mark_turn(self, event: AstrMessageEvent, request: ProviderRequest):
        origin = event.unified_msg_origin
        if (
            not self.allowed(origin)
            or not event.platform_meta.support_proactive_message
            or not request.conversation
            or not event.get_extra(NORMAL_CHAT)
            or not await self.session_enabled(origin)
        ):
            return
        channel = channel_of(event)
        PendingChat.cancel(channel)
        turn = Turn(
            origin,
            channel,
            request.conversation.cid,
            event.get_extra("_trace_persona_id"),
            event.get_extra("enable_default_system_prompt") is not False,
            asyncio.get_running_loop().time(),
            merged_human=(event.get_extra("san_si_er_xing.merged_dialogue.v1") or {}).get("text", ""),
        )
        self.turns[channel] = turn
        event.set_extra(TURN, turn)

    @filter.on_agent_done(priority=-1200)
    async def mark_reply(
        self, event: AstrMessageEvent, run_context, response: LLMResponse | None
    ):
        turn = event.get_extra(TURN)
        if (
            not turn
            or not response
            or response.role != "assistant"
            or not response.completion_text.strip()
            or response.tools_call_name
            or event.is_stopped()
            or event.get_extra("agent_stop_requested")
            or event.get_extra("san_si_er_xing.superseded")
        ):
            return
        # The agent hook omits its routing details. The local runner is still
        # registered during this hook and carries the actual successful provider.
        module = sys.modules.get("astrbot.core.pipeline.process_stage.follow_up")
        runner = getattr(module, "_ACTIVE_AGENT_RUNNERS", {}).get(turn.origin)
        if runner and runner.run_context is run_context:
            provider = runner.provider
            override = runner.req.model if provider not in runner.fallback_providers else None
        elif SessionServiceManager is None:
            agent = getattr(run_context, "context", None)
            if getattr(agent, "event", None) is not event:
                return
            selected = event.get_extra("selected_provider")
            provider = (self.context.get_provider_by_id(selected) if selected
                        else await self.context.get_using_provider_async(umo=turn.origin))
            override = None
        else:
            return
        if provider:
            turn.provider_id = provider.meta().id
            turn.model = override or provider.get_model()

    @filter.after_message_sent(priority=12000)
    async def reply_sent(self, event: AstrMessageEvent):
        self.schedule(event, ResultContentType.LLM_RESULT)

    @filter.on_decorating_result(priority=12000)
    async def stream_finished(self, event: AstrMessageEvent):
        # AstrBot has already delivered native streams at STREAMING_FINISH.
        self.schedule(event, ResultContentType.STREAMING_FINISH)

    def schedule(self, event, result_type):
        art = event.get_extra("literary_arts.delivered")
        if (
            self.config.get("interop_enabled", True)
            and self.config.get("link_literary_arts", True)
            and isinstance(art, dict)
            and art.get("version") == 1
            and {"paint", "music", "novel", "read", "room"}.intersection(
                art.get("kinds", [art.get("kind")])
            )
        ):
            return
        turn = event.get_extra(TURN)
        result = event.get_result()
        if (
            not turn
            or not turn.provider_id
            or not turn.model
            or turn.task
            or not self.current(turn)
            or event.get_extra("agent_user_aborted")
            or not result
            or result.result_content_type != result_type
            or not result.get_plain_text().strip()
            or not event._has_send_oper
        ):
            return
        last_send = asyncio.get_running_loop().time()
        turn.task = asyncio.create_task(self.continue_chat(turn, last_send, time.time(), event))
        self.tasks[turn.task] = turn
        turn.task.add_done_callback(self.tasks.pop)
        self.notify_memory("companion_follow_up_started", event, turn.task)

    def notify_memory(self, method, *args):
        if not self.config.get("interop_enabled", True):
            return
        try:
            star = self.context.get_registered_star(
                "astrbot_plugin_short_term_memory_share"
            )
            callback = (
                getattr(star.star_cls, method, None) if star and star.activated else None
            )
            if callable(callback):
                callback(*args)
        except Exception as error:  # noqa: BLE001
            logger.warning("有来有往未能同步续聊状态（%s）", type(error).__name__)

    def current(self, turn):
        return self.turns.get(turn.channel) is turn and self.allowed(turn.origin)

    async def session_view(self, turn):
        origin = turn.origin
        if not self.current(turn):
            return None
        config = self.context.get_config(umo=origin)
        if not await self.session_enabled(origin):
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

        resolve = self.context.persona_manager.resolve_selected_persona
        if "agent" in config:
            persona_id, persona, special = await resolve(umo=origin, platform_name=platform.meta().name)
        else:
            persona_id, persona, _, special = await resolve(
                umo=origin,
                conversation_persona_id=conversation.persona_id,
                platform_name=platform.meta().name,
                provider_settings=config.get("provider_settings", {}),
            )
        if persona_id != turn.persona_id:
            return None
        prompt = (
            CHATUI_SPECIAL_DEFAULT_PERSONA_PROMPT
            if special and turn.use_default_prompt
            else (persona or {}).get("prompt", "")
        )
        examples = (persona or {}).get("_begin_dialogs_processed") or []
        return conversation.history or "[]", prompt, examples

    async def continue_chat(self, turn, last_send, quiet_since, event):
        loop = asyncio.get_running_loop()
        try:
            for sent_count in range(self.pacing.max_follow_ups):
                now = loop.time()
                wait_range = self.pacing.wait_range(
                    now - last_send, now - turn.last_request
                )
                if not self.current(turn) or wait_range is None:
                    break
                await asyncio.sleep(random.uniform(*wait_range))
                deadline = last_send + self.pacing.max_wait_seconds
                if sent_count == 0 and self.config.get("interop_enabled", True):
                    sticker = event.get_extra("active_sticker.expression_task")
                    if sticker and not sticker.done():
                        async with asyncio.timeout_at(deadline):
                            await asyncio.gather(asyncio.shield(sticker), return_exceptions=True)
                sent = await self.consider_reply(
                    turn, quiet_since, deadline, sent_count
                )
                if sent is None:
                    break
                last_send, quiet_since = sent
        except TimeoutError:
            pass
        except Exception as error:
            logger.warning(f"有来有往本次续聊未能完成：{error}")
        finally:
            if self.turns.get(turn.channel) is turn:
                self.turns.pop(turn.channel, None)

    async def consider_reply(
        self, turn, quiet_since, deadline, sent_count
    ) -> tuple[float, float] | None:
        origin = turn.origin
        session = MessageSession.from_str(origin)
        loop = asyncio.get_running_loop()
        lease = None
        try:
            async with asyncio.timeout_at(deadline):
                async with session_lock_manager.acquire_lock(origin):
                    view = await self.session_view(turn)
                if not view or not self.current(turn):
                    return
                history, persona, examples = view
                messages = json.loads(history)
                dialogue = recent_dialogue(messages, sent_count)
                if not dialogue or dialogue[-1]["role"] != "assistant":
                    return

                if turn.merged_human:
                    for message in reversed(dialogue):
                        if message["role"] == "user":
                            message["content"] = turn.merged_human[-6000:]
                            break

                peers = await self.companions.peers(origin)
                lease = self.companions.claim(
                    peers, origin, quiet_since, deadline - loop.time()
                )
                if lease is False or not self.current(turn):
                    return
                chance = self.companions.follow_up_probability(peers, origin)
                if chance < 1.0 and random.random() >= chance:
                    return
                if not self.current(turn):
                    return
                turn.last_request = loop.time()
                response = await self.context.llm_generate(
                    chat_provider_id=turn.provider_id,
                    model=turn.model,
                    conversation_id=turn.cid,
                    system_prompt=persona,
                    contexts=deepcopy(examples) + dialogue,
                    prompt=FOLLOW_UP,
                )
                text = response.completion_text
                candidate = text.strip()
                if (
                    response.role != "assistant"
                    or not candidate
                    or candidate.strip("`'\"。.!！").upper() == "WAIT"
                ):
                    return

                async with session_lock_manager.acquire_lock(origin):
                    if await self.session_view(turn) != view or not self.current(turn):
                        return
                if not self.current(turn) or not self.companions.current(
                    lease, peers, origin
                ):
                    return
                if loop.time() >= deadline:
                    return
                platform = self.context.get_platform_inst(session.platform_id)
                chain = MessageChain().message(text)
                if not platform or not await send_follow_up(platform, session, chain):
                    return
                last_send = loop.time()
                sent_at = self.companions.sent(lease)
                turn.committing = True
                self.notify_memory(
                    "companion_follow_up_sent", origin, asyncio.current_task(), text
                )

            await self.save_follow_up(turn, session, platform, chain, text)
            return last_send, sent_at
        finally:
            turn.committing = False
            self.companions.release(lease)

    async def save_follow_up(self, turn, session, platform, chain, text):
        origin = turn.origin
        manager = self.context.conversation_manager
        async with session_lock_manager.acquire_lock(origin):
            if await manager.get_curr_conversation_id(origin) != turn.cid:
                return
            conversation = await manager.get_conversation(origin, turn.cid)
            if not conversation:
                return
            history = json.loads(conversation.history or "[]")
            history.append({"role": "assistant", "content": text})
            await manager.update_conversation(origin, turn.cid, history=history)

        settings = self.context.get_config(umo=origin).get("provider_ltm_settings", {})
        if (
            session.message_type == MessageType.GROUP_MESSAGE
            and platform.meta().name != "webchat"
            and settings.get("group_message_history_enable", False)
        ):
            try:
                await self.context.message_history_manager.insert_message_chain(
                    platform_id=session.platform_id,
                    user_id=origin,
                    message_chain=chain,
                    role="bot",
                    sender_id="bot",
                    sender_name="bot",
                    max_messages=max(
                        1, int(settings.get("group_message_history_max_cnt", 700))
                    ),
                )
            except Exception:
                logger.exception("有来有往未能记录群聊发送历史")

    async def terminate(self):
        self.closing = True
        tasks = list(self.tasks.items())
        for task, turn in tasks:
            if not turn.committing:
                task.cancel()
        await asyncio.gather(*(task for task, _ in tasks), return_exceptions=True)
        self.turns.clear()
