"""Owner-operated native AGY ACP pilot, never an inference API or public bot.
Run only in an independently confined, non-root user with its own AGY login.
No model fallback, context exports, Memory Hub or production integrations.
"""
import argparse
import asyncio
import json
import os
from pathlib import Path
import sys


class ACPError(RuntimeError):
    pass


class NativeAgent:
    def __init__(self, proc, event, timeout=120):
        self.proc, self.event, self.timeout = proc, event, timeout
        self.seq = 0
        self.session = None
        self.failed = False
        self.busy = asyncio.Lock()

    async def send(self, data):
        self.proc.stdin.write((json.dumps({'jsonrpc': '2.0', **data}) + '\n').encode())
        await self.proc.stdin.drain()

    async def _request(self, method, params):
        if self.failed:
            raise ACPError('Session closed after an uncertain result; no automatic retry')
        self.seq += 1
        request_id = self.seq
        async def exchange():
            await self.send({'id': request_id, 'method': method, 'params': params})
            while True:
                line = await self.proc.stdout.readline()
                if not line:
                    raise ACPError('Native agent disconnected')
                msg = json.loads(line)
                if msg.get('jsonrpc') != '2.0':
                    raise ACPError('Invalid ACP message')
                if 'method' in msg:
                    if 'id' in msg:
                        # No permission escalation or client-side filesystem/terminal execution.
                        if msg['method'] == 'session/request_permission':
                            await self.send({'id': msg['id'], 'result': {'outcome': {'outcome': 'cancelled'}}})
                        else:
                            await self.send({'id': msg['id'], 'error': {'code': -32601, 'message': 'Unsupported client method'}})
                    elif msg['method'] == 'session/update':
                        payload = msg.get('params', {})
                        if self.session and payload.get('sessionId') == self.session:
                            self.event(payload.get('update', {}))
                    continue
                if msg.get('id') != request_id:
                    raise ACPError('Unexpected ACP response ID')
                if 'error' in msg:
                    raise ACPError('Native agent returned an error; inspect its own UI')
                return msg['result']
        try:
            return await asyncio.wait_for(exchange(), self.timeout)
        except (Exception, asyncio.CancelledError):
            self.failed = True
            raise

    async def open(self, workspace):
        async with self.busy:
            if self.session:
                raise ACPError('Already opened')
            result = await self._request('initialize', {'protocolVersion': 1, 'clientCapabilities': {}})
            if result.get('protocolVersion') != 1:
                self.failed = True
                raise ACPError('Unsupported ACP version')
            new = await self._request('session/new', {'cwd': str(workspace), 'mcpServers': []})
            self.session = new.get('sessionId')
            if not self.session:
                self.failed = True
                raise ACPError('No native session ID')
            self.event({'sessionUpdate': 'native_session', 'configOptions': new.get('configOptions', [])})

    async def prompt(self, text):
        async with self.busy:
            if not self.session:
                raise ACPError('No session')
            result = await self._request('session/prompt', {'sessionId': self.session, 'prompt': [{'type': 'text', 'text': text}]})
            # Keep native stop reasons visible. No retry, no fallback, no duplicate send.
            self.event({'sessionUpdate': 'native_stop', 'stopReason': result.get('stopReason')})
            return result


def display(event):
    # Terminal UI, not an inference API. Show native progress and configuration.
    print(json.dumps(event, ensure_ascii=False), flush=True)


async def interactive(binary, workspace):
    if os.geteuid() == 0:
        raise ACPError('Root is forbidden')
    home = Path.home().resolve()
    workspace = workspace.resolve(strict=True)
    if workspace == home or home not in workspace.parents or not workspace.is_dir():
        raise ACPError('Workspace must be a dedicated directory beneath the isolated home')
    proc = await asyncio.create_subprocess_exec(str(binary), 'acp', '--sandbox', '--process-per-session',
                                                cwd=workspace, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE, stderr=None,
                                                limit=2 * 1024 * 1024)
    try:
        agent = NativeAgent(proc, display, timeout=300)
        await agent.open(workspace)
        while True:
            prompt = await asyncio.to_thread(input, 'Owner> ')
            if prompt == '/quit':
                break
            if prompt.strip():
                await agent.prompt(prompt)
    finally:
        if proc.returncode is None:
            proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--binary', type=Path, required=True)
    p.add_argument('--workspace', type=Path, required=True)
    p.add_argument('--isolated-account-confirmed', action='store_true', required=True,
                   help='Operator has verified OS-level confinement; not a sandbox by itself')
    a = p.parse_args()
    asyncio.run(interactive(a.binary.resolve(strict=True), a.workspace))


if __name__ == '__main__':
    main()
