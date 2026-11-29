"""Local two-review wire regression. Run with a Carry executable as the sole argument."""

from contextlib import contextmanager
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Queue
import selectors
import subprocess
import sys
import tempfile
import threading
import time
from urllib.request import ProxyHandler, Request, build_opener


@contextmanager
def provider():
    reviews = Queue()
    writes = iter([4_000, 0, 0, 0])

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            review = self.path == '/review'
            if not review and self.path != '/v1/responses':
                self.send_error(404)
                return
            output = []
            if review:
                advice = dict(protected=[], removable=[], memories=[], title=None)
                output = [dict(type='message', role='assistant', content=[
                    dict(type='output_text', text=json.dumps(advice)),
                ])]
            write = next(writes) if review else 0
            cached = 3_500 if review and not write else 0
            reply = json.dumps(dict(status='completed', output=output, usage=dict(
                input_tokens=4_200, output_tokens=1,
                input_tokens_details=dict(cached_tokens=cached, cache_write_tokens=write),
            ))).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)
            if review:
                reviews.put(body)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', reviews
        finally:
            server.shutdown()
            thread.join()


def settled(state):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        files = list(state.glob('*.json'))
        if len(files) == 1:
            current = json.loads(files[0].read_text())
            if not (current.get('background_review_pending') or current.get('primary_pending')):
                return
        time.sleep(0.025)
    raise RuntimeError('fixture did not settle')


def marker_ends(body):
    return [i + 1 for i, item in enumerate(body['input'])
            if isinstance(item.get('content'), list) and any(
                b.get('prompt_cache_breakpoint', {}).get('mode') == 'explicit'
                for b in item['content'])]


def unmarked(items):
    cloned = deepcopy(items)
    for item in cloned:
        if isinstance(item.get('content'), list):
            for block in item['content']:
                block.pop('prompt_cache_breakpoint', None)
    return cloned


def run(binary):
    http = build_opener(ProxyHandler({}))
    with provider() as (upstream, reviews), tempfile.TemporaryDirectory() as temp:
        home = Path(temp)
        state = home / 'state'
        env = {
            'HOME': temp, 'TMPDIR': temp, 'PATH': os.defpath,
            'CARRY_PROXY_UPSTREAM_KEY': 'fixture-primary',
            'CARRY_PROXY_CLASSIFIER_KEY': 'fixture-reviewer',
            'CARRY_PROXY_REVIEW_MIN_PRIMARY_TOKENS': '0',
            'CARRY_PROXY_REVIEW_MIN_NEW_TOKENS': '0',
            'CARRY_PROXY_REVIEW_BACKOFF_FACTOR': '1',
            'CARRY_PROXY_REVIEW_EVERY_REQUESTS': '1',
        }
        argv = [binary, 'proxy', '--listen', '127.0.0.1:0', '--state-dir', str(state),
                '--mode', 'audit', '--upstream-url', upstream + '/v1/responses',
                '--classifier-url', upstream + '/review', '--classifier-model', 'gpt-6-luna',
                '--classifier-cache-policy', 'openai-explicit', '--bootstrap-min-input-bytes', '8388608']

        @contextmanager
        def proxy():
            with subprocess.Popen(argv, cwd=home, env=env, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True) as process:
                try:
                    with selectors.DefaultSelector() as sel:
                        sel.register(process.stdout, selectors.EVENT_READ)
                        if not sel.select(5):
                            raise RuntimeError('fixture could not read the proxy listener')
                    prefix = 'CARRY_PROXY_LISTEN '
                    banner = process.stdout.readline().strip()
                    if not banner.startswith(prefix):
                        raise RuntimeError('fixture proxy did not start')
                    url = 'http://' + banner.removeprefix(prefix)
                    with http.open(url + '/health', timeout=5) as result:
                        assert result.status == 200
                    yield url
                finally:
                    process.kill()
                    process.wait(timeout=5)

        def next_review(url, size):
            items = [dict(role='user', content='task'), *[
                item for index in range(size) for item in (
                    dict(role='assistant', content=f'synthetic evidence {index} ' * 800),
                    dict(role='user', content=f'proceed {index}'),
                )]]
            assert reviews.empty()
            for _ in range(3):
                body = dict(model='gpt-6-luna', input=items, prompt_cache_key='review-boundary-fixture')
                req = Request(url + '/v1/responses', data=json.dumps(body).encode(), headers={
                    'Content-Type': 'application/json', 'x-carry-session': 'review-boundary-fixture',
                })
                with http.open(req, timeout=5) as result:
                    assert json.load(result)['status'] == 'completed'
                settled(state)
                if not reviews.empty():
                    review = reviews.get_nowait()
                    assert reviews.empty(), 'fixture expected exactly one review'
                    return review
            raise RuntimeError('fixture did not observe a reviewer request')

        with proxy() as url:
            first = next_review(url, 1)
            append = next_review(url, 2)
            repeat = next_review(url, 2)
        with proxy() as url:
            restarted = next_review(url, 3)
        old, = marker_ends(first)
        for review in (first, append, repeat, restarted):
            assert review['prompt_cache_options']['mode'] == 'explicit'
            assert review['prompt_cache_key'] == first['prompt_cache_key']
            assert unmarked(first['input'][:old]) == unmarked(review['input'][:old]), (
                'fixture did not preserve the stable source prefix')
            assert all(review['input'][i - 1]['role'] == 'user' for i in marker_ends(review))
        ends = [marker_ends(review) for review in (append, repeat, restarted)]
        assert old < max(ends[0]) == max(ends[1]) < max(ends[2]), (
            'fixture did not reach append, repeat, and restarted-append boundaries')
        assert all(markers == [old, max(markers)] for markers in ends), (
            f'previously written reviewer breakpoint omitted: prior {old}, subsequent {ends}')


if __name__ == '__main__':
    binary = sys.argv[1] if len(sys.argv) == 2 else os.environ['CARRY_TEST_BINARY']
    run(str(Path(binary).resolve(strict=True)))
