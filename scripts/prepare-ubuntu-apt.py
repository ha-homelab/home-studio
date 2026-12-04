#!/usr/bin/env python3
"""Use the canonical archive only on verified ephemeral Ubuntu Actions hosts."""
import argparse
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tempfile


SLOW_ARCHIVE = re.compile(
    r'(?<!\S)https?://(?:(?:[a-z0-9-]+\.)*ec2\.archive\.ubuntu\.com|azure\.archive\.ubuntu\.com)'
    r'/ubuntu(?=/?(?:\s|$))')
CANONICAL_ARCHIVE = 'https://archive.ubuntu.com/ubuntu'
HTTPS_FALLBACK = re.compile(r'https://archive\.ubuntu\.com/ubuntu/?(?=\s|$)')


def require_host():
    """A local or self-hosted machine must never have its apt configuration changed."""
    if not (os.environ.get('GITHUB_ACTIONS') == 'true' and
            os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted' and
            os.environ.get('RUNNER_OS') == 'Linux' and sys.platform == 'linux' and
            platform.freedesktop_os_release().get('ID') == 'ubuntu'):
        raise ValueError('Archive preparation requires a GitHub-hosted Ubuntu Actions runner')


def rewrite_archive(text):
    """Keep signatures, suites, components, other repositories and comments intact."""
    result = []
    for line in text.splitlines(keepends=True):
        active, marker, comment = line.partition('#')
        result.append(SLOW_ARCHIVE.sub(CANONICAL_ARCHIVE, active) + marker + comment)
    return ''.join(result)


def prepare_mirror_list(text):
    """Leave only the image-provisioned HTTPS archive when a regional mirror is listed.

    Azure can serve package archives continuously but far too slowly to trip
    APT's idle timeout, so an installation spends its whole job budget inside
    `apt-get install` instead of failing over to the fallback
    (actions/runner-images#14823). The hosted image already provisions an HTTPS
    archive entry, so the slow regional entry is removed rather than rewritten.
    """
    lines = text.splitlines(keepends=True)
    fallback = any(HTTPS_FALLBACK.match(line.strip()) for line in lines
                   if not line.lstrip().startswith('#'))
    prepared = []
    for line in lines:
        active, _, _ = line.partition('#')
        if fallback and SLOW_ARCHIVE.match(active):
            continue
        prepared.append(rewrite_archive(line))
    return ''.join(prepared)


def source_paths(root):
    # Ubuntu uses either one-line or deb822 sources. Hosted images can instead
    # reference mirror+file:/etc/apt/apt-mirrors.txt; keep that indirection intact.
    candidates = [root / 'sources.list', *sorted((root / 'sources.list.d').glob('*.list')),
                  *sorted((root / 'sources.list.d').glob('*.sources')),
                  *sorted(root.glob('apt-mirrors*.txt'))]
    for path in candidates:
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError('Refusing a symlinked apt source')
    return [path for path in candidates if path.is_file()]


def replace_source(path, text):
    require_host()
    # Copy into the existing root-owned file, retaining its mode/ownership.
    # No shell, apt command, trust override or persistent sudo configuration.
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8') as temporary:
        temporary.write(text)
        temporary.flush()
        subprocess.run(['/usr/bin/sudo', '-n', '/usr/bin/cp', '--', temporary.name, str(path)],
                       check=True, timeout=15, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def prepare(root=Path('/etc/apt'), *, replace=replace_source):
    require_host()
    changes = []
    for path in source_paths(root):
        before = path.read_text(encoding='utf-8')
        after = (prepare_mirror_list(before) if path.name.startswith('apt-mirrors')
                 else rewrite_archive(before))
        if after != before:
            changes.append((path, after))
    for path, text in changes:
        replace(path, text)
        if path.read_text(encoding='utf-8') != text:
            raise RuntimeError('The selected archive was not written correctly')
    return {'schema': 1, 'status': 'prepared' if changes else 'unchanged',
            'from': 'slow regional archive mirror', 'to': CANONICAL_ARCHIVE,
            'files': [str(path) for path, _ in changes]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=Path('acceptance-artifacts/ubuntu-apt.json'))
    args = parser.parse_args(argv)
    try:
        result = prepare()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        # Avoid leaking source contents or subprocess diagnostics into CI output.
        result = {'schema': 1, 'status': 'failed', 'error': type(error).__name__}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result))
    return 1 if result['status'] == 'failed' else 0


if __name__ == '__main__':
    sys.exit(main())
