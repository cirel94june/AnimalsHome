"""Socket-free regression tests for the optional raw-first handoff gate."""
import asyncio
from datetime import datetime

import memory_hub_bridge as bridge
import memory_hub_jobs as jobs


def test_raw_first_never_scans_or_calls_model(monkeypatch, tmp_path):
    def forbidden(*args, **kwargs):
        raise AssertionError("raw-first handoff accessed backend")
    outbox = tmp_path / "outbox.db"
    outbox.write_bytes(b"synthetic outbox sentinel")
    monkeypatch.setattr(bridge, "OUTBOX_PATH", outbox)
    monkeypatch.setenv("MEMORY_HUB_HANDOFF_MODE", "raw_first")
    monkeypatch.setattr(bridge, "load_config", forbidden)
    monkeypatch.setattr(jobs, "_due_handoffs", forbidden)
    monkeypatch.setattr(jobs, "write_handoff", forbidden)
    monkeypatch.setattr(jobs, "complete", forbidden)
    assert asyncio.run(jobs.run_handoffs()) == {}
    assert outbox.read_bytes() == b"synthetic outbox sentinel"


def test_legacy_and_unknown_modes_keep_original_behavior(monkeypatch):
    cfg = {"enabled": True}
    seen = []
    monkeypatch.setattr(bridge, "load_config", lambda: cfg)
    monkeypatch.setattr(bridge, "_is_active", lambda cfg: True)
    monkeypatch.setattr(bridge, "_in_cooldown", lambda kind: False)
    monkeypatch.setattr(jobs, "_status", {"handoff": {}, "dream": {}})
    monkeypatch.setattr(jobs, "_due_handoffs", lambda now: [{"actor": "aion", "last_private_ts": 100}])
    async def write(actor, session_ts, *, now):
        seen.append((actor, session_ts, now))
        return "saved"
    monkeypatch.setattr(jobs, "write_handoff", write)
    for mode in (None, "legacy", "unknown"):
        if mode is None:
            monkeypatch.delenv("MEMORY_HUB_HANDOFF_MODE", raising=False)
        else:
            monkeypatch.setenv("MEMORY_HUB_HANDOFF_MODE", mode)
        assert asyncio.run(jobs.run_handoffs(2000)) == {"aion": "saved"}
    assert seen == [("aion", 100, 2000)] * 3


def test_raw_first_preserves_dream_schedule(monkeypatch, tmp_path):
    monkeypatch.setenv("MEMORY_HUB_HANDOFF_MODE", "raw_first")
    monkeypatch.setattr(bridge, "load_config", lambda: {"enabled": True})
    monkeypatch.setattr(bridge, "_is_active", lambda cfg: True)
    monkeypatch.setattr(bridge, "_in_cooldown", lambda kind: False)
    monkeypatch.setattr(jobs, "JOBS_PATH", tmp_path / "jobs.json")
    monkeypatch.setattr(jobs, "_status", {"handoff": {}, "dream": {}})
    monkeypatch.setattr(jobs, "dream_actors", lambda: ["aion", "connor", "ai3"])
    seen = []
    async def dream(actor):
        seen.append(actor)
        return "dreamed"
    monkeypatch.setattr(jobs, "dream_for", dream)
    async def run():
        now = datetime(2026, 12, 2, 4, tzinfo=jobs.LOCAL_TZ)
        assert await jobs.run_handoffs() == {}
        assert await jobs.run_dreams(now) == dict.fromkeys(["aion", "connor", "ai3"], "dreamed")
        assert await jobs.run_dreams(now) == {}
    asyncio.run(run())
    assert seen == ["aion", "connor", "ai3"]
