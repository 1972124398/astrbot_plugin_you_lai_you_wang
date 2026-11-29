"""Optional use of the companion plugins already registered with AstrBot."""

import time
import uuid

from astrbot.core.star.session_plugin_manager import SessionPluginManager

ROLES = (
    "short_term_mood",
    "self_cognition",
    "self_amusement",
    "daily_routine",
    "play_together",
)
ROLE = "you_lai_you_wang"


def call(peer, method, *args, **kwargs):
    hook = getattr(peer, method, None)
    if hook:
        try:
            return hook(*args, **kwargs)
        except Exception:
            # Optional peers can be reloading or expose a different interface version.
            pass
    return {}


class Companions:
    def __init__(self, context, config):
        self.context, self.config = context, config

    async def peers(self, origin):
        if not self.config.get("interop_enabled", True):
            return {}
        allowed = self.context.get_config(umo=origin).get("plugin_set", ["*"])
        peers = {}
        for role in ROLES:
            name = "astrbot_plugin_" + role
            star = self.context.get_registered_star(name)
            peer = star.star_cls if star and star.activated else None
            if not peer or getattr(peer, "closing", False):
                continue
            config = getattr(peer, "config", {})
            if not config.get("enabled", True) or not config.get(
                "interop_enabled", True
            ):
                continue
            if (
                "*" in allowed or name in allowed
            ) and await SessionPluginManager.is_plugin_enabled_for_session(
                origin, name
            ):
                peers[role] = peer
        return peers

    @staticmethod
    def playing(peers, origin):
        snapshot = call(peers.get("play_together"), "companion_snapshot", origin) or {}
        game = snapshot.get("current_game") or {}
        return game.get("phase") in {"invite", "playing", "ending"}

    def background(self, peers, origin, persona, sender):
        values = {
            "此刻的心境": call(
                peers.get("short_term_mood"), "companion_snapshot", origin
            ),
            "你记得的相处背景": call(
                peers.get("self_cognition"),
                "companion_snapshot",
                origin,
                persona=persona or "default",
            ),
            "这段相处的气氛": call(
                peers.get("self_amusement"), "companion_snapshot", origin
            ),
        }
        if ":FriendMessage:" in origin:
            values["对方平时的作息线索"] = call(
                peers.get("daily_routine"),
                "companion_timing",
                origin,
                sender=sender,
                persona=persona or "default",
            )
        return {key: value for key, value in values.items() if value}

    def claim(self, peers, origin, quiet_since, time_left):
        if self.playing(peers, origin):
            return False
        state = getattr(self.context, "_w1_companion_v1", None) if peers else None
        if not state:
            return None
        now = time.monotonic()
        active = state["idle"]
        if (
            state["last_sent"] > quiet_since
            or any(
                end > now
                for owners in state["turns"].values()
                for end in owners.values()
            )
            or (active and active["until"] > now)
        ):
            return False
        lease = {
            "token": uuid.uuid4().hex,
            "owner": ROLE,
            "revision": state["revision"],
            "last_sent": state["last_sent"],
            "until": now + time_left,
        }
        state["idle"] = lease
        return state, lease

    def current(self, claim, peers, origin):
        if self.playing(peers, origin):
            return False
        if claim is None:
            return True
        state, lease = claim
        return (
            state["idle"] is lease
            and state["revision"] == lease["revision"]
            and state["last_sent"] == lease["last_sent"]
            and time.monotonic() < lease["until"]
        )

    @staticmethod
    def release(claim):
        if claim:
            state, lease = claim
            if state["idle"] is lease:
                state["idle"] = None

    def sent(self, claim, peers, origin, text, persona):
        sent_at = time.time()
        if claim:
            claim[0]["last_sent"] = sent_at
        call(
            peers.get("self_amusement"),
            "companion_observe",
            {
                "version": 1,
                "source": ROLE,
                "kind": "initiative",
                "origin": origin,
                "id": uuid.uuid4().hex,
                "time": sent_at,
                "data": {"text": text, "persona": persona},
            },
        )
        return sent_at
