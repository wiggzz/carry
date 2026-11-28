"""Pi's public Responses transport and exact native session for protected SCB."""
import json
import os
from pathlib import Path
import shlex
import stat
import uuid

try:
    from scripts.model_catalog import pi_model
except ModuleNotFoundError:
    from model_catalog import pi_model

PI_VERSION = '0.84.2'
BINARY = '/opt/scb-harness/bin/pi'
SESSION_FILE = 'scb-session.jsonl'
PROVIDER = 'openai-benchmark'


def configure(home, base_url, model):
    config = home / '.pi' / 'agent'
    config.mkdir(parents=True, exist_ok=False)
    models = {'providers': {PROVIDER: {'baseUrl': base_url, 'api': 'openai-responses',
                'apiKey': '$OPENAI_API_KEY', 'models': [pi_model(model, name=model)]}}}
    (config / 'models.json').write_text(json.dumps(models) + '\n')
    (config / 'settings.json').write_text(json.dumps({'retry': {'enabled': False}}) + '\n')


def command(binary, *, home, model, reasoning, prompt):
    return [binary, '--offline', '--no-approve', '--no-extensions', '--no-skills',
            '--no-prompt-templates', '--no-themes', '--no-context-files',
            '--mode', 'json', '--provider', PROVIDER, '--model', model, '--thinking', reasoning,
            '--session', str(home / SESSION_FILE), '--print', prompt]


def session_id(header):
    ident = header.get('id')
    if header.get('type') != 'session' or not isinstance(ident, str) or str(uuid.UUID(ident)) != ident:
        raise ValueError('invalid Pi session header')
    return ident


def require_session(path, expected):
    # The file is under our exact, per-arm bind mount. Never open symlinks,
    # special files or hard links created by an agent, or copy the whole trace.
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as stream:
            st = os.fstat(stream.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ValueError('unsafe Pi session file')
            header = stream.readline(8192)
            if not header.endswith(b'\n') or session_id(json.loads(header)) != expected:
                raise ValueError('Pi session identity changed')
    except (OSError, ValueError, AttributeError) as error:
        raise ValueError('Pi cannot resume its original session') from error


def terminal_turn(stdout):
    """Pi JSON mode can exit 0 even after a terminal provider error."""
    events = (json.loads(line) for line in stdout.splitlines() if line.strip())
    first = next(events, {})
    ident = session_id(first)
    final = None
    for event in events:
        if event.get('type') == 'agent_end':
            final = event['messages'][-1] if event.get('messages') else None
    if not final or final.get('role') != 'assistant' or final.get('stopReason') != 'stop':
        raise ValueError('Pi did not complete its final assistant turn')
    return ident


def make_agent(*, settings, network, image, problem_name, session_path, mark_checkpoint):
    # Delayed import keeps plan and credential-free component tests usable
    # independently of the pinned official runner's Python environment.
    from slop_code.agent_runner.agent import Agent
    from slop_code.agent_runner.agents.utils import HOME_PATH
    from slop_code.agent_runner.models import AgentCostLimits, AgentError

    class PiAgent(Agent):
        attempted = False
        native_id = None
        runtime = None
        current = None

        @classmethod
        def _from_config(cls, *args, **kwargs):
            raise NotImplementedError('use the protected SCB factory')

        def setup(self, session):
            self.reset()
            self.runtime = session.spawn(env_vars={'HOME': HOME_PATH}, image=image, disable_setup=True)

        def run_checkpoint(self, task):
            self.current = mark_checkpoint()
            return super().run_checkpoint(task)

        def run(self, task):
            self.prompt = task
            if self.attempted:
                self.verify_session(self.native_id)
            self.attempted = True
            argv = command(BINARY, home=Path(HOME_PATH), model=settings['model'],
                           reasoning=settings['reasoning'], prompt=task)
            token = network['client_token']
            result = None
            for event in self.runtime.stream(shlex.join(argv), {'OPENAI_API_KEY': token},
                                             settings['timeout_seconds']):
                if event.kind == 'finished':
                    result = event.result
            if result is None:
                raise AgentError('Pi process did not return a runtime result')
            self.stdout = (result.stdout or '').replace(token, '[REDACTED]')
            self.stderr = (result.stderr or '').replace(token, '[REDACTED]')
            if result.timed_out or result.exit_code != 0:
                raise AgentError('Pi timed out or exited unsuccessfully')
            try:
                ident = session_id(json.loads(self.stdout.split('\n', 1)[0]))
                if self.native_id is not None and ident != self.native_id:
                    raise ValueError('Pi returned a different session on resume')
            except (ValueError, AttributeError):
                self.current['pi_session_error'] = True
                raise
            self.verify_session(ident)
            self.native_id = ident
            self.current['pi_session_id'] = ident
            terminal_turn(self.stdout)

        def verify_session(self, ident):
            try:
                require_session(session_path, ident)
            except ValueError:
                self.current['pi_session_error'] = True
                raise

        def reset(self):
            # Official AgentRunner resets between checkpoints. Retain only the
            # intentional session and workspace, not the prior invocation trace.
            self.prompt = self.stdout = self.stderr = ''

        def save_artifacts(self, path):
            path.mkdir(parents=True, exist_ok=True)
            for name, content in [('prompt.txt', self.prompt), ('stdout.jsonl', self.stdout),
                                  ('stderr.log', self.stderr)]:
                (path / name).write_text(content)

        def cleanup(self):
            if self.runtime is not None:
                self.runtime.cleanup()
                self.runtime = None

    return PiAgent('pi', problem_name, AgentCostLimits(cost_limit=0, net_cost_limit=0, max_retries=0),
                   pricing=None, verbose=False)
