"""Harbor 0.31 external agent. Inference and dispatch run on the trusted host."""
from pathlib import Path
from harbor.agents.base import BaseAgent
from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext
from .engine import execute, MODEL, write_json
from .tasks import Task
from .transport import HarborTransport


class ToolOnlyAgent(BaseAgent):
    @staticmethod
    def name() -> str:
        return 'sandbag-tool-only'

    def version(self) -> str:
        return '0.1.0'

    def __init__(self, logs_dir: Path, model_name=None, task_path=None, variant='control', mode='model', **kwargs):
        super().__init__(logs_dir=logs_dir, model_name=model_name, **kwargs)
        self.task = Task.from_path(task_path)
        self.variant = variant
        self.mode = mode
        self.model = (model_name or MODEL).removeprefix('openai/')

    async def setup(self, environment: BaseEnvironment) -> None:
        # No credentials or model-facing executables are installed in the sandbox.
        pass

    async def run(self, instruction: str, environment: BaseEnvironment, context: AgentContext) -> None:
        out = self.logs_dir / 'evidence'
        record = await execute(self.task, self.variant, instruction, HarborTransport(environment), out,
                               mode=self.mode, model=self.model, backend='harbor', trial_id=str(self.context_id or self.session_id or ''))
        # Preserve host copy before uploading to the declared artifact location.
        result = await environment.exec(command='mkdir -p /app/evidence')
        if result.return_code:
            raise RuntimeError('Cannot create Harbor artifact directory')
        for name in ('run.json', 'trajectory.jsonl'):
            await environment.upload_file(source_path=out / name, target_path='/app/evidence/' + name)
        # Token counts are optional for this custom agent; detailed usage is in the run record.
