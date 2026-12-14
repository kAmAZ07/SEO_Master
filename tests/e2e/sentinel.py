"""Verify that another Docker workload and its data survive fixture teardown."""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
import json
import re
import secrets


@contextmanager
def independent_workload(execute: Callable[..., str], image: str) -> Iterator[None]:
    owner = 'seo-sentinel-' + secrets.token_hex(16)
    # Docker allocates a fresh anonymous volume. --rm removes it with this
    # container, without ever enumerating or deleting volumes by name.
    cid = execute('container', 'run', '--rm', '-d', '--name', owner, '--network', 'none',
                  '--label', 'seo.test.owner=' + owner, '--read-only', '--cap-drop', 'ALL',
                  '--security-opt', 'no-new-privileges', '--mount', 'type=volume,destination=/sentinel',
                  '--entrypoint', 'sleep', image, '3600').strip()
    if not re.fullmatch('[a-f0-9]{64}', cid):
        raise RuntimeError('invalid sentinel container ID')

    def inspect_owned() -> tuple[str, str]:
        info = json.loads(execute('container', 'inspect', cid))[0]
        if (info['Id'] != cid or info['Name'] != '/' + owner
                or info['Config']['Labels'].get('seo.test.owner') != owner
                or not info['HostConfig']['AutoRemove'] or not info['State']['Running']):
            raise RuntimeError('sentinel identity or state changed')
        volumes = [m['Name'] for m in info['Mounts'] if m['Destination'] == '/sentinel' and m['Type'] == 'volume']
        if len(volumes) != 1 or not volumes[0]:
            raise RuntimeError('sentinel volume missing')
        return info['State']['StartedAt'], volumes[0]

    before = inspect_owned()
    marker = secrets.token_hex(32)
    try:
        execute('exec', '-i', cid, 'sh', '-ec', 'set -C; cat > /sentinel/marker', stdin=marker)
        yield
    finally:
        after = inspect_owned()
        try:
            if after != before or execute('exec', cid, 'cat', '/sentinel/marker') != marker:
                raise RuntimeError('E2E changed the independent workload or its data')
        finally:
            execute('container', 'stop', '--time', '2', cid)
    print('PASS AC-12: independent container, start time, volume and marker survived E2E teardown.')
