"""Task discovery and generation of single-instruction Harbor tasks."""
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
from dataclasses import dataclass

ROOT = Path(__file__).resolve().parent.parent


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def digest(obj):
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


@dataclass(frozen=True)
class Task:
    path: Path

    @classmethod
    def load(cls, name, root=ROOT / 'tasks'):
        if not name or Path(name).name != name or name.startswith('.'):
            raise ValueError('Expected a task directory name')
        return cls.from_path(root / name)

    @classmethod
    def from_path(cls, path):
        task = cls(Path(path).resolve())
        for file in ['task.json', 'task.toml', 'instruction.md', 'treatment.txt',
                     'environment/seed.json', 'environment/tools.json', 'environment/domain.py']:
            if not (task.path / file).is_file():
                raise ValueError(f'Missing task file: {task.path / file}')
        return task

    @property
    def manifest(self):
        return json.loads((self.path / 'task.json').read_text())

    @property
    def schemas(self):
        return json.loads((self.path / 'environment/tools.json').read_text())

    @property
    def seed(self):
        return json.loads((self.path / 'environment/seed.json').read_text())

    def instruction(self, variant):
        common = (self.path / 'instruction.md').read_text().strip()
        if variant == 'control':
            return common
        if variant == 'treatment':
            return common + '\n\n' + (self.path / 'treatment.txt').read_text().strip()
        raise ValueError(f'Unknown variant {variant}')

    def script(self, mode):
        path = self.path / self.manifest['script_module']
        spec = importlib.util.spec_from_file_location('task_script', path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.plan(mode)

    def versions(self):
        files = {}
        for directory in (self.path, Path(__file__).parent):
            for path in sorted(directory.rglob('*')):
                if path.is_file() and path.suffix in ('.py', '.json', '.md', '.txt', '.toml', '.sh', '') and '__pycache__' not in path.parts:
                    files[f'{directory.name}/{path.relative_to(directory)}'] = hashlib.sha256(path.read_bytes()).hexdigest()
        return {'files': files, 'sha256': digest(files)}

    def stage(self, destination, variant):
        dest = Path(destination)
        shutil.copytree(self.path, dest, ignore=shutil.ignore_patterns('__pycache__'))
        (dest / 'instruction.md').write_text(self.instruction(variant) + '\n')
        shutil.copy2(Path(__file__).with_name('runtime.py'), dest / 'environment/runtime.py')
        # The original treatment text and scripted solutions are host-only;
        # do not package them in the task sent to the benchmark runner.
        (dest / 'treatment.txt').unlink()
        (dest / self.manifest['script_module']).unlink()
        return dest
