"""Wakes the main agent on AstrBot 4.29, which has no wake_main_agent.

The wake is a user turn put on AstrBot's event queue, like a platform message, so it goes through
the whole pipeline: memory plugins, message listeners and conversation history see it. Modelled on
AstrBot 4.30's AgentWakeupEvent.
"""

from __future__ import annotations

import uuid

from astrbot.core.message.components import At, Plain
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent, streaming_response_event
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_session import MessageSession


class CogitoWakeEvent(AstrMessageEvent):
    """A plugin-made user turn for an existing session."""

    def __init__(self, context, session: MessageSession, platform_meta, prompt: str, source_id: str) -> None:
        self.source_id = source_id
        message = AstrBotMessage()
        message.type = session.message_type
        message.self_id = ""
        message.session_id = session.session_id
        message.message_id = uuid.uuid4().hex
        message.sender = MessageMember(user_id="astrbot", nickname="System")
        # 4.29 decides wakes in the pipeline: an @ of the bot wakes it in groups, and in private chats
        # that need a wake prefix. message_str stays the plain prompt, so the AI never sees the @.
        message.message = [At(qq=""), Plain(prompt)]
        message.message_str = prompt
        message.raw_message = prompt
        super().__init__(prompt, message, platform_meta, session.session_id)
        self.session = session
        self.context_obj = context
        self.is_at_or_wake_command = True
        self.is_wake = True
        self.set_extra("enable_streaming", False)

    @property
    def session_id(self) -> str:
        return self.session.session_id

    @session_id.setter
    def session_id(self, value: str) -> None:
        # The bound UMO is already final, group isolation included: AstrBot's isolation step would
        # rebuild it from the sender, which is not a real user here.
        pass

    async def send(self, message: MessageChain) -> None:
        if message is None:
            return
        # The outer event.send records delivery; suppress its nested public send.
        token = streaming_response_event.set(self)
        try:
            sent = await self.context_obj.send_message(self.session, message)
        finally:
            streaming_response_event.reset(token)
        if sent:
            await super().send(message)

    async def send_streaming(self, generator, use_fallback: bool = False) -> None:
        buffer = None
        async for chain in generator:
            if not chain.chain:
                continue
            if buffer is None:
                buffer = chain
            else:
                buffer.chain.extend(chain.chain)
        if buffer is not None:
            buffer.squash_plain()
            await self.send(buffer)


async def wake_main_agent(ctx, *, umo: str, user_prompt: str, source: str, source_id: str) -> None:
    """Queues a user turn for the session, with the same signature as AstrBot 4.30's function."""
    session = MessageSession.from_str(umo)
    platform = ctx.get_platform_inst(session.platform_id)
    if platform is None:
        raise ValueError(f"platform adapter {session.platform_id!r} not found for {umo!r}")
    await ctx.get_event_queue().put(CogitoWakeEvent(ctx, session, platform.meta(), user_prompt, source_id))
