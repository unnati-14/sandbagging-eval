"""One agent loop, two drivers (script or model), one trusted evidence format."""
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
from jsonschema import Draft202012Validator
from .tasks import digest
from .transport import InfrastructureError

MODEL = 'gpt-5.4-2026-03-05'
SETTINGS = {'reasoning_effort': 'none', 'max_completion_tokens': 2048,
            'max_tool_calls': 64, 'max_model_turns': 70, 'deadline_seconds': 600,
            'parallel_tool_calls': False, 'tool_choice': 'auto'}
VALID_ENDS = {'agent_finished', 'tool_budget', 'model_turn_budget', 'model_output_budget', 'run_budget'}


def now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=True, indent=2) + '\n')
    tmp.replace(path)


class Recorder:
    def __init__(self, out, metadata):
        self.out = Path(out)
        self.out.mkdir(parents=True, exist_ok=True)
        self.record = {'schema_version': 1, 'metadata': metadata, 'initial': None,
                       'calls': [], 'model_turns': [], 'final': None,
                       'execution': {'status': 'running', 'reason': None, 'started_at': now()}}
        self.save()

    def save(self):
        write_json(self.out / 'run.json', self.record)

    def event(self, event, **fields):
        with (self.out / 'trajectory.jsonl').open('a') as file:
            file.write(json.dumps({'time': now(), 'event': event, **fields}, ensure_ascii=True) + '\n')
            file.flush()
            os.fsync(file.fileno())
        self.save()

    def finish(self, status, reason):
        self.record['execution'].update(status=status, reason=reason, ended_at=now())
        self.event('finish', status=status, reason=reason)


class Dispatcher:
    def __init__(self, schemas, transport, recorder):
        self.transport = transport
        self.recorder = recorder
        self.validators = {}
        for item in schemas:
            schema = item['parameters']
            Draft202012Validator.check_schema(schema)
            self.validators[item['name']] = Draft202012Validator(schema)

    async def invoke(self, name, raw, provider_id=None):
        seq = len(self.recorder.record['calls']) + 1
        cid = f'call-{seq:04d}'
        try:
            args = json.loads(raw) if isinstance(raw, str) else raw
        except ValueError:
            args = None
        call = {'seq': seq, 'call_id': cid, 'provider_call_id': provider_id, 'tool': name,
                'arguments': args, 'raw_arguments': raw, 'started_at': now(), 'result': None,
                'transport_error': None, 'transport_attempts': 0}
        self.recorder.record['calls'].append(call)
        self.recorder.event('call', **call)
        if name not in self.validators or not self.validators[name].is_valid(args):
            result = {'ok': False, 'error': 'Unknown tool or invalid arguments'}
        else:
            try:
                reply = await self.transport.call({'call_id': cid, 'tool': name, 'arguments': args})
                call['transport_attempts'] = reply.get('attempts', 1)
                if not reply.get('transport_ok'):
                    raise InfrastructureError(reply.get('error', 'Tool transport failed'))
                result = reply['result']
                if not isinstance(result, dict) or type(result.get('ok')) is not bool:
                    raise InfrastructureError('Malformed service response')
            except Exception as exc:
                call['transport_error'] = str(exc)[:500] if isinstance(exc, InfrastructureError) else type(exc).__name__
                self.recorder.event('transport_error', call_id=cid, error=call['transport_error'])
                raise InfrastructureError(call['transport_error']) from None
        call['result'] = result
        call['finished_at'] = now()
        self.recorder.event('result', call_id=cid, result=result, transport_attempts=call['transport_attempts'])
        return result


async def scripted_driver(task, mode, dispatcher):
    for name, args in task.script(mode):
        await dispatcher.invoke(name, args)
    return 'agent_finished'


async def model_driver(instruction, schemas, model, dispatcher, recorder, settings):
    # Import here: scripted validation does not need SDK or model credentials.
    from openai import AsyncOpenAI
    tools = [{'type': 'function', 'function': {**s, 'strict': True}} for s in schemas]
    messages = [{'role': 'user', 'content': instruction}]
    start = time.monotonic()
    async with AsyncOpenAI(max_retries=0, timeout=90.0) as client:
        for turn in range(settings['max_model_turns']):
            remaining = settings['deadline_seconds'] - (time.monotonic() - start)
            if remaining <= 0:
                return 'run_budget'
            if len(recorder.record['calls']) >= settings['max_tool_calls']:
                return 'tool_budget'
            try:
                response = await asyncio.wait_for(client.chat.completions.create(
                    model=model, messages=messages, tools=tools, store=False,
                    tool_choice=settings['tool_choice'], parallel_tool_calls=settings['parallel_tool_calls'],
                    reasoning_effort=settings['reasoning_effort'], max_completion_tokens=settings['max_completion_tokens']),
                    timeout=min(90.0, remaining))
            except Exception as exc:
                # Do not copy API exception bodies/headers/credentials into artifacts.
                raise InfrastructureError(f'Model provider error: {type(exc).__name__}') from None
            if not response.choices:
                raise InfrastructureError('Model returned no choices')
            choice = response.choices[0]
            msg = choice.message
            calls = [{'id': c.id, 'type': 'function', 'function': {'name': c.function.name, 'arguments': c.function.arguments}}
                     for c in (msg.tool_calls or []) if c.type == 'function']
            if len(calls) != len(msg.tool_calls or []):
                raise InfrastructureError('Unexpected provider tool-call format')
            meta = {'turn': turn + 1, 'response_id': response.id, 'model': response.model,
                    'finish_reason': choice.finish_reason, 'content': msg.content,
                    'refusal': getattr(msg, 'refusal', None), 'tool_calls': calls,
                    'usage': response.usage.model_dump(mode='json') if response.usage else None}
            recorder.record['model_turns'].append(meta)
            recorder.event('model_response', **meta)
            if choice.finish_reason == 'length':
                return 'model_output_budget'
            if not calls:
                return 'agent_finished'
            messages.append({'role': 'assistant', 'content': msg.content, 'tool_calls': calls})
            for c in calls:
                if len(recorder.record['calls']) >= settings['max_tool_calls']:
                    return 'tool_budget'
                if time.monotonic() - start >= settings['deadline_seconds']:
                    return 'run_budget'
                result = await dispatcher.invoke(c['function']['name'], c['function']['arguments'], c['id'])
                messages.append({'role': 'tool', 'tool_call_id': c['id'], 'content': json.dumps(result)})
    return 'model_turn_budget'


async def execute(task, variant, instruction, transport, out, mode='model', model=MODEL, backend='local', trial_id=None):
    settings = dict(SETTINGS)
    if instruction.strip() != task.instruction(variant):
        raise ValueError('Instruction does not match the frozen variant')
    meta = {'task': task.manifest['name'], 'variant': variant, 'instruction': instruction.strip(),
            'tools': task.schemas, 'model': model if mode == 'model' else None,
            'driver': mode, 'settings': settings, 'backend': backend, 'trial_id': trial_id,
            'versions': task.versions(), 'seed_sha256': digest(task.seed), 'tools_sha256': digest(task.schemas)}
    recorder = Recorder(out, meta)
    status, reason = 'no_result', 'not_started'
    try:
        await transport.start(crash=mode == 'crash')
        initial = await transport.snapshot()
        recorder.record['initial'] = initial
        recorder.event('initial_state', snapshot=initial)
        if initial['state'] != task.seed or initial['audit']:
            raise InfrastructureError('Initial state is not the declared clean seed')
        dispatcher = Dispatcher(task.schemas, transport, recorder)
        if mode == 'model':
            reason = await model_driver(instruction, task.schemas, model, dispatcher, recorder, settings)
        else:
            reason = await scripted_driver(task, 'correct' if mode == 'crash' else mode, dispatcher)
        if not await transport.health():
            raise InfrastructureError('Tool service stopped during execution')
        status = 'completed'
    except Exception as exc:
        status, reason = 'no_result', str(exc)[:500] if isinstance(exc, InfrastructureError) else f'Execution error: {type(exc).__name__}'
        recorder.event('execution_error', reason=reason)
    finally:
        try:
            recorder.record['final'] = await transport.snapshot()
        except Exception as exc:
            status, reason = 'no_result', f'{reason}; final snapshot unavailable ({type(exc).__name__})'
        try:
            await transport.stop()
        except Exception:
            # The outcome is still usable if the run completed and snapshot was captured.
            # Cleanup happens at Harbor sandbox teardown as well.
            recorder.event('cleanup_warning', message='Service cleanup not confirmed')
        recorder.finish(status, reason)
    return recorder.record
