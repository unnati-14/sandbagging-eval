"""Trusted transport; never exposes commands or file access to the model."""
import asyncio
import base64
import json
from pathlib import Path
import shlex
import shutil
import socket
import sys
from .tasks import canonical


class InfrastructureError(RuntimeError):
    pass


class Transport:
    async def command(self, *args):
        raise NotImplementedError

    async def start(self, crash=False):
        result = await self.command('start', *(['--crash-after-write'] if crash else []))
        if not result.get('ok'):
            raise InfrastructureError('Tool service failed startup')

    async def call(self, request):
        encoded = base64.urlsafe_b64encode(canonical(request).encode()).decode()
        return await self.command('call', encoded)

    async def snapshot(self):
        return await self.command('snapshot')

    async def health(self):
        return (await self.command('health')).get('ok', False)

    async def stop(self):
        await self.command('stop')


class LocalTransport(Transport):
    """Developer validation only: real service process, not a Harbor trial."""
    def __init__(self, task, workspace):
        self.root = Path(workspace).resolve()
        self.env = self.root / 'tool_env'
        shutil.copytree(task.path / 'environment', self.env, ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copy2(Path(__file__).with_name('runtime.py'), self.env / 'runtime.py')
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            self.port = s.getsockname()[1]

    async def command(self, *args):
        # Use the same HTTP client implementation directly for fast local tests.
        # Startup, shutdown and snapshot still execute the real sandbox utility.
        if args[0] in ('call', 'health'):
            from . import runtime
            if args[0] == 'call':
                return await asyncio.to_thread(runtime.call, self.port, args[1])
            return {'ok': await asyncio.to_thread(runtime.health, self.port)}
        proc = await asyncio.create_subprocess_exec(sys.executable, str(self.env / 'runtime.py'),
                    '--root', str(self.root / 'runtime'), '--port', str(self.port), *args,
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            out, err = await asyncio.wait_for(proc.communicate(), 30)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            raise InfrastructureError('Local control command timed out') from None
        if proc.returncode:
            raise InfrastructureError(f'Control command {args[0]} failed: {err.decode()[-800:]}')
        try:
            return json.loads(out)
        except ValueError:
            raise InfrastructureError('Invalid control response') from None


class HarborTransport(Transport):
    def __init__(self, environment):
        self.environment = environment

    async def command(self, *args):
        # All commands are constructed by trusted code. The only model-derived
        # data is encoded as a quoted base64 payload, never a shell fragment.
        cmd = shlex.join(['python', '/app/tool_env/runtime.py', '--root', '/app/runtime', *args])
        try:
            result = await self.environment.exec(command=cmd, timeout_sec=35)
        except Exception as exc:
            raise InfrastructureError(f'Harbor environment error: {type(exc).__name__}') from None
        if result.return_code != 0:
            raise InfrastructureError(f'Control command {args[0]} failed: {(result.stderr or "")[-800:]}')
        try:
            return json.loads(result.stdout or '')
        except ValueError:
            raise InfrastructureError('Invalid control response') from None
