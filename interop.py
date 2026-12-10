"""Optional use of the companion plugins already registered with AstrBot."""

import time
import uuid

try:
    from astrbot.core.star.session_plugin_manager import SessionPluginManager
except ModuleNotFoundError:
    SessionPluginManager = None

TIMING_ROLES = (
    "self_cognition",
    "self_amusement",
    "daily_routine",
    "play_together",
    "literary_arts",
)
ROLE = "you_lai_you_wang"
MOOD_ROLE = "short_term_mood"
MORE_LIKELY = (
    "joy",
    "affection",
    "curiosity",
    "playfulness",
    "mischief",
    "anticipation",
    "longing",
    "amusement",
    "absorption",
)
LESS_LIKELY = (
    "fatigue",
    "sadness",
    "anxiety",
    "hesitation",
    "irritability",
    "awkwardness",
)


class Companions:
    def __init__(self, context, config):
        self.context, self.config = context, config

    async def peers(self, origin):
        if not self.config.get("interop_enabled", True):
            return {}
        config = self.context.get_config(umo=origin)
        allowed = config.get("plugin_set", ["*"])
        disabled = config.get("disabled_plugins", [])
        roles = (*TIMING_ROLES, MOOD_ROLE) if self.mood_influence else TIMING_ROLES
        peers = {}
        for role in roles:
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
            if name not in disabled and ("*" in allowed or name in allowed) and (
                SessionPluginManager is None
                or await SessionPluginManager.is_plugin_enabled_for_session(origin, name)
            ):
                peers[role] = peer
        return peers

    @property
    def mood_influence(self):
        return max(0, min(100, self.config.get("mood_influence_percent", 50))) / 100

    def follow_up_probability(self, peers, origin):
        strength = self.mood_influence
        snapshot = getattr(peers.get(MOOD_ROLE), "companion_snapshot", None)
        if not strength or not snapshot:
            return 1.0
        try:
            levels = snapshot(origin)["levels"]
            eager = max(levels.get(name, 0.0) for name in MORE_LIKELY)
            reserved = max(levels.get(name, 0.0) for name in LESS_LIKELY)
            # The strongest cues on each side balance mixed moods.
            return 1.0 - strength * (1.0 - eager + reserved) / 2
        except Exception:
            return 1.0

    @staticmethod
    def playing(peers, origin):
        snapshot_for = getattr(peers.get("play_together"), "companion_snapshot", None)
        if not snapshot_for:
            return False
        try:
            snapshot = snapshot_for(origin) or {}
        except Exception:
            return False
        game = snapshot.get("current_game") or {}
        return game.get("phase") in {"invite", "playing", "ending"}

    def claim(self, peers, origin, quiet_since, time_left):
        if self.playing(peers, origin):
            return False
        coordinates_timing = any(role in peers for role in TIMING_ROLES)
        state = (
            getattr(self.context, "_w1_companion_v1", None)
            if coordinates_timing
            else None
        )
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

    @staticmethod
    def sent(claim):
        sent_at = time.time()
        if claim:
            claim[0]["last_sent"] = sent_at
        return sent_at
