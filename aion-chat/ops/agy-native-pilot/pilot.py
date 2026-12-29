"""Owner-operated native AGY ACP pilot, never an inference API or public bot.
Run only in an independently confined, non-root user with its own AGY login.
No model fallback, context exports, Memory Hub or production integrations.
"""
import argparse
import asyncio
import json
import os
import re
from pathlib import Path
import sys
import socket
import struct
import tempfile


class ACPError(RuntimeError):
    pass


def valid_model_id(value):
    return isinstance(value,str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/+\-]{0,159}",value) is not None


def model_catalog(config_options):
    """Only the native model select option; no account, tool or mode metadata."""
    if not isinstance(config_options,list):
        raise ACPError("native_models_unavailable")
    rows=[item for item in config_options if isinstance(item,dict) and item.get("id")=="model"]
    if len(rows)!=1 or rows[0].get("type")!="select":
        raise ACPError("native_models_unavailable")
    option=rows[0]
    raw=option.get("options")
    current=option.get("currentValue")
    if not isinstance(raw,list) or not valid_model_id(current):
        raise ACPError("native_models_unavailable")
    models=[]
    for item in raw:
        if not isinstance(item,dict):
            raise ACPError("native_models_unavailable")
        # ACP select groups contain options; only model values are returned.
        items=item.get("options") if "group" in item else [item]
        if not isinstance(items,list):
            raise ACPError("native_models_unavailable")
        for row in items:
            if not isinstance(row,dict) or not valid_model_id(row.get("value")):
                raise ACPError("native_models_unavailable")
            value=row["value"]
            name=row.get("name",value)
            if not isinstance(name,str) or len(name)>200 or not name.strip() or any(ord(ch)<32 for ch in name):
                raise ACPError("native_models_unavailable")
            if any(old["id"]==value for old in models):
                raise ACPError("native_models_unavailable")
            models.append({"id":value,"name":name})
            if len(models)>200:
                raise ACPError("native_models_unavailable")
    if not models:
        raise ACPError("native_models_unavailable")
    return {"models":models,"current":current}


class NativeAgent:
    def __init__(self, proc, event, timeout=120):
        self.proc, self.event, self.timeout = proc, event, timeout
        self.seq = 0
        self.session = None
        self.config_options = None
        self.supports_images = False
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
                            update=payload.get('update', {})
                            if isinstance(update,dict) and update.get("sessionUpdate")=="config_option_update":
                                self.config_options=update.get("configOptions")
                            self.event(update)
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

    async def open(self, workspace, *, mcp_servers=None):
        async with self.busy:
            if self.session:
                raise ACPError('Already opened')
            result = await self._request('initialize', {'protocolVersion': 1, 'clientCapabilities': {}})
            if result.get('protocolVersion') != 1:
                self.failed = True
                raise ACPError('Unsupported ACP version')
            caps=result.get('agentCapabilities') or {}
            self.supports_images=(caps.get('promptCapabilities') or {}).get('image') is True
            new = await self._request('session/new', {'cwd': str(workspace), 'mcpServers': list(mcp_servers or [])})
            self.session = new.get('sessionId')
            if not self.session:
                self.failed = True
                raise ACPError('No native session ID')
            self.config_options=new.get('configOptions')
            self.event({'sessionUpdate': 'native_session', 'configOptions': new.get('configOptions', [])})

    def models(self):
        return model_catalog(self.config_options)

    async def select_model(self, value):
        async with self.busy:
            info=self.models()
            if not valid_model_id(value) or value not in {m["id"] for m in info["models"]}:
                raise ACPError("native_model_unavailable")
            if info["current"]!=value:
                result=await self._request("session/set_config_option",
                    {"sessionId":self.session,"configId":"model","value":value})
                self.config_options=result.get("configOptions")
                if self.models()["current"]!=value:
                    raise ACPError("native_model_unconfirmed")
            return value

    async def prompt(self, text, *, images=None):
        async with self.busy:
            if not self.session:
                raise ACPError('No session')
            if images and not self.supports_images:
                raise ACPError('native_image_unsupported')
            blocks=[{'type':'text','text':text}]
            if images:
                blocks += [{'type':'image',**img} for img in images]
            result = await self._request('session/prompt', {'sessionId': self.session, 'prompt': blocks})
            # Keep native stop reasons visible. No retry, no fallback, no duplicate send.
            self.event({'sessionUpdate': 'native_stop', 'stopReason': result.get('stopReason')})
            return result


MEMORY_FAILURE = "记忆工具暂不可用，不代表没有这段经历。"
MCP_MAX = 64 * 1024


def valid_query(query):
    return isinstance(query, str) and 0 < len(query.strip()) <= 80 and len(query) <= 80 and all(ord(ch)>=32 for ch in query)


def descendant_of(pid, root):
    """Only the current ACP process tree may use its session socket."""
    if type(pid) is not int or type(root) is not int or min(pid,root)<=1:
        return False
    for _ in range(32):
        if pid == root:
            return True
        if pid <= 1:
            return False
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
            pid = int(stat.rsplit(")",1)[1].split()[1])
        except (OSError, ValueError, IndexError, UnicodeError):
            return False
    return False


class MemoryRelay:
    """Ephemeral, one ACP process, at most two reads per live Home prompt."""
    def __init__(self, workspace, proc):
        self.workspace = Path(workspace)
        self.proc = proc
        self.temp = None
        self.server = None
        self.callback = None
        self.used = 0
        self.lock = asyncio.Lock()

    async def start(self):
        self.temp = tempfile.TemporaryDirectory(prefix=".agy-memory-",dir=self.workspace)
        self.path = Path(self.temp.name)/"read.sock"
        try:
            self.server = await asyncio.start_unix_server(self._handle,path=str(self.path),limit=MCP_MAX)
            self.path.chmod(0o600)
        except BaseException:
            await self.close()
            raise
        return [{"name":"household_memory","command":"/usr/bin/python3",
                 "args":[str(Path(__file__).resolve()),"--memory-stdio",str(self.path)],"env":[]}]

    def activate(self, callback):
        if self.callback is not None or not callable(callback):
            raise ACPError("memory relay already active")
        self.used=0
        self.callback=callback

    async def deactivate(self):
        async with self.lock:
            self.callback=None

    async def _handle(self, reader, writer):
        outcome={"ok":False,"text":MEMORY_FAILURE}
        try:
            peer=writer.get_extra_info("socket")
            pid,uid,_ = struct.unpack("3i",peer.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
            if (uid != os.geteuid() or self.proc.returncode is not None
                    or not descendant_of(pid,self.proc.pid)):
                raise ValueError()
            # Bind the arrival to the active callback, not whatever turn wakes later.
            callback=self.callback
            if callback is None:
                raise ValueError()
            line=await asyncio.wait_for(reader.readline(),3)
            req=json.loads(line)
            if not line.endswith(b"\n") or len(line)>1024 or not isinstance(req,dict) or set(req)!={"query"} or not valid_query(req["query"]):
                raise ValueError()
            async with self.lock:
                if callback is not self.callback or self.used>=2 or self.proc.returncode is not None:
                    raise ValueError()
                self.used+=1
                result=await asyncio.wait_for(callback(req["query"].strip()),18)
                if not isinstance(result,str) or len(result)>8000:
                    raise ValueError()
                outcome={"ok":True,"text":result}
        except Exception:
            pass
        try:
            writer.write((json.dumps(outcome,ensure_ascii=False)+"\n").encode())
            await asyncio.wait_for(writer.drain(),3)
        except (OSError,asyncio.TimeoutError):
            pass
        finally:
            writer.close()
            try: await writer.wait_closed()
            except OSError: pass

    async def close(self):
        await self.deactivate()
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
            self.server=None
        if self.temp is not None:
            self.temp.cleanup()
            self.temp=None


def memory_socket_lookup(path, query):
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as sock:
            sock.settimeout(20)
            sock.connect(str(path))
            sock.sendall((json.dumps({"query":query},ensure_ascii=False)+"\n").encode())
            with sock.makefile("rb") as reader:
                raw=reader.readline(MCP_MAX+1)
            if not raw.endswith(b"\n") or len(raw)>MCP_MAX:
                raise ValueError()
            result=json.loads(raw)
            if (not isinstance(result,dict) or set(result)!={"ok","text"}
                    or type(result["ok"]) is not bool or not isinstance(result["text"],str) or len(result["text"])>8000):
                raise ValueError()
            return result
    except (ValueError,OSError):
        return {"ok":False,"text":MEMORY_FAILURE}


def memory_stdio(path, source=None, sink=None):
    source=source or sys.stdin
    sink=sink or sys.stdout
    schema={"type":"object","properties":{"query":{"type":"string","maxLength":80,"minLength":1}},
            "required":["query"],"additionalProperties":False}
    while True:
        line=source.readline(MCP_MAX+1)
        if not line:
            break
        if len(line)>MCP_MAX or not line.endswith("\n"):
            return
        try:
            request=json.loads(line)
        except ValueError:
            continue
        if not isinstance(request,dict) or request.get("jsonrpc")!="2.0" or "id" not in request:
            continue
        rid=request["id"];method=request.get("method");params=request.get("params",{})
        response={"jsonrpc":"2.0","id":rid}
        if method=="initialize":
            offered=params.get("protocolVersion") if isinstance(params,dict) else None
            version=offered if offered in ("2024-11-05","2025-03-26","2025-06-18","2025-11-25") else "2025-03-26"
            response["result"]={"protocolVersion":version,"capabilities":{"tools":{}},
                "serverInfo":{"name":"household_memory","version":"1.0"}}
        elif method=="ping":
            response["result"]={}
        elif method=="tools/list":
            response["result"]={"tools":[{"name":"memory_search","description":"Read your existing visible memories for this conversation by keyword. No writing or cross-member access.",
                "inputSchema":schema,"annotations":{"readOnlyHint":True,"destructiveHint":False,"idempotentHint":True,"openWorldHint":False}}]}
        elif method=="tools/call":
            args=params.get("arguments") if isinstance(params,dict) else None
            if not isinstance(params,dict) or params.get("name")!="memory_search" or not isinstance(args,dict) or set(args)!={"query"} or not valid_query(args["query"]):
                result={"ok":False,"text":MEMORY_FAILURE}
            else:
                result=memory_socket_lookup(path,args["query"].strip())
            response["result"]={"content":[{"type":"text","text":result["text"]}],"isError":not result["ok"]}
        else:
            response["error"]={"code":-32601,"message":"Unsupported memory tool method"}
        sink.write(json.dumps(response,ensure_ascii=False)+"\n")
        sink.flush()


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
    if len(sys.argv)==3 and sys.argv[1]=="--memory-stdio":
        path=Path(sys.argv[2])
        workspace=(Path.home()/"workspace").resolve()
        if (not path.is_absolute() or path.name!="read.sock" or not path.parent.name.startswith(".agy-memory-")
                or path.parent.resolve().parent!=workspace):
            raise ACPError("invalid memory socket")
        memory_stdio(path)
        return
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--binary', type=Path, required=True)
    p.add_argument('--workspace', type=Path, required=True)
    p.add_argument('--isolated-account-confirmed', action='store_true', required=True,
                   help='Operator has verified OS-level confinement; not a sandbox by itself')
    a = p.parse_args()
    asyncio.run(interactive(a.binary.resolve(strict=True), a.workspace))


if __name__ == '__main__':
    main()
