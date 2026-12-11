"""Synthetic backend and real harmless child; no SDK or network."""
import asyncio
import sys
import pytest
from tg_codex_supervisor import Supervisor, Refused
from tg_codex_lease import Lease


@pytest.fixture
def lease(tmp_path):
    p = tmp_path / "profile"
    p.mkdir(mode=0o700)
    f = p / "sdk.lease"
    f.write_bytes(b"idle\n")
    f.chmod(0o600)
    return Lease(p)


class Backend:
    def __init__(self):
        self.starts = self.stops = 0
        self.started = asyncio.Event()
        self.stopping = asyncio.Event()
        self.release = asyncio.Event()
        self.release.set()
        self.fail_start = False
        self.fail_stop = False
        self.confirm = True

    async def start(self):
        self.starts += 1
        self.started.set()
        if self.fail_start:
            raise RuntimeError("fixture")
        return self

    async def stop(self):
        self.stops += 1
        self.stopping.set()
        await self.release.wait()
        if self.fail_stop:
            raise RuntimeError("fixture")
        return self.confirm


def test_denial_no_start_and_exclusive_lease(lease):
    async def scenario():
        b = Backend()
        s = Supervisor(b, lease)
        with pytest.raises(Refused, match="admission"):
            async with s.process(lambda: False):
                pytest.fail("denied")
        assert b.starts == b.stops == 0
        async with s.process(lambda: True):
            with pytest.raises(Refused, match="busy"):
                async with s.process(lambda: True):
                    pytest.fail("concurrent")
        async with s.process(lambda: True):
            pass
        assert b.starts == b.stops == 2
    asyncio.run(scenario())


def test_partial_start_failure_is_cleaned_up(lease):
    async def scenario():
        b = Backend()
        b.fail_start = True
        s = Supervisor(b, lease)
        with pytest.raises(RuntimeError):
            async with s.process(lambda: True):
                pytest.fail("start failed")
        assert b.stops == 1 and not s.poisoned
        b.fail_start = False
        async with s.process(lambda: True):
            pass
    asyncio.run(scenario())


@pytest.mark.parametrize("raises", [False, True])
def test_uncertain_cleanup_blocks_future_launch(raises, lease):
    async def scenario():
        b = Backend()
        b.confirm = False
        b.fail_stop = raises
        s = Supervisor(b, lease)
        with pytest.raises(Refused, match="cleanup"):
            async with s.process(lambda: True):
                pass
        assert s.poisoned
        with pytest.raises(Refused, match="cleanup"):
            async with s.process(lambda: True):
                pytest.fail("poisoned")
        assert b.starts == b.stops == 1
    asyncio.run(scenario())


def test_repeated_cancel_waits_for_cleanup(lease):
    async def scenario():
        b = Backend()
        b.release.clear()
        s = Supervisor(b, lease)
        async def run():
            async with s.process(lambda: True):
                await asyncio.Future()
        task = asyncio.create_task(run())
        await b.started.wait()
        task.cancel()
        await b.stopping.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        with pytest.raises(Refused, match="busy"):
            async with s.process(lambda: True):
                pytest.fail("cleanup pending")
        b.release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not s.poisoned and b.stops == 1
    asyncio.run(scenario())


def test_real_child_reaped_in_offline_test_sandbox(lease):
    async def scenario():
        class Child:
            proc = None
            async def start(self):
                self.proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-c", "import time; time.sleep(30)",
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL)
                return self.proc
            async def stop(self):
                if self.proc.returncode is None:
                    self.proc.kill()
                await self.proc.wait()
                return self.proc.returncode is not None
        b = Child()
        s = Supervisor(b, lease)
        async with s.process(lambda: True) as proc:
            assert proc.returncode is None
        assert proc.returncode is not None and not s.poisoned
    asyncio.run(scenario())

def test_new_supervisor_cannot_bypass_uncertain_cleanup(lease):
    async def scenario():
        b=Backend()
        b.confirm=False
        s=Supervisor(b,lease)
        with pytest.raises(Refused,match="cleanup"):
            async with s.process(lambda:True):
                pass
        other=Backend()
        replacement=Supervisor(other,lease)
        with pytest.raises(Refused,match="cleanup"):
            async with replacement.process(lambda:True):
                pytest.fail("stale lease")
        assert other.starts==other.stops==0
    asyncio.run(scenario())


def test_two_instances_same_profile_exclude_each_other(lease):
    async def scenario():
        b,other=Backend(),Backend()
        first,second=Supervisor(b,lease),Supervisor(other,lease)
        async with first.process(lambda:True):
            with pytest.raises(Refused,match="busy"):
                async with second.process(lambda:True):
                    pytest.fail("concurrent")
            assert other.starts==other.stops==0
        async with second.process(lambda:True):
            pass
        assert other.starts==other.stops==1
    asyncio.run(scenario())
