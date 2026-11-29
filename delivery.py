"""Deliver a follow-up without mistaking an SDK route for a send result."""

import sys


async def send_follow_up(platform, session, chain) -> bool:
    if platform.meta().name == "wechat_native":
        # This adapter imports its session parser and exposes a boolean send API.
        module = sys.modules.get(type(platform).__module__)
        session_target = getattr(module, "session_target", None)
        if not session_target:
            return False
        target = session_target(session.session_id, platform.native_config.account_id)
        return bool(await platform.send_chain(target, chain))

    # Core adapters commonly return None after sending, and propagate failures.
    return await platform.send_by_session(session, chain) is not False
