#!/usr/bin/env python3
"""Expand the reviewed browser inventory into required GitHub Actions rows."""
import argparse
import json
import re
from pathlib import Path

MANIFEST = Path(__file__).with_suffix('.json')
ENGINES = {'chromium', 'firefox', 'webkit'}
TIERS = ('core', 'full')


def load_manifest(path=MANIFEST):
    manifest = json.loads(path.read_text(encoding='utf-8'))
    if manifest['schema'] != 1:
        raise ValueError('Unsupported browser matrix schema')
    current = manifest['current_playwright']
    if current not in manifest['playwright'] or len(manifest['playwright']) < 3:
        raise ValueError('The current and two historical Playwright snapshots are required')
    for version, toolchain in manifest['playwright'].items():
        if not re.fullmatch(r'\d+\.\d+\.\d+', version):
            raise ValueError('Playwright versions must be exact')
        if set(toolchain['browsers']) != ENGINES:
            raise ValueError('Every snapshot must cover all three browser engines')
        for package in toolchain['packages'].values():
            if not re.fullmatch(r'sha512-[A-Za-z0-9+/]{86}==', package['integrity']):
                raise ValueError('Every npm package requires SHA-512 integrity')
        for browser in toolchain['browsers'].values():
            if not browser['revision'].isdigit() or not re.fullmatch(r'\d+(\.\d+)+', browser['version']):
                raise ValueError('Browser version and revision must be pinned')
    return manifest


def core_policy(manifest):
    """Read the reviewed core tier and reject any row it does not describe."""
    policy = manifest.get('core')
    if not isinstance(policy, dict) or set(policy) != {
            'playwright', 'profiles', 'channels', 'chrome_for_testing', 'native'}:
        raise ValueError('The core tier must name playwright, profiles, channels, '
                         'chrome_for_testing and native')
    playwright = manifest['current_playwright'] if policy['playwright'] == 'current' \
        else policy['playwright']
    if playwright not in manifest['playwright']:
        raise ValueError('The core tier requires a known Playwright snapshot')
    profiles = policy['profiles']
    if not profiles or set(profiles) - ({'desktop'} | set(manifest['touch_profiles'])):
        raise ValueError('The core tier requires known profiles')
    if set(policy['channels']) - set(manifest['channels']):
        raise ValueError('The core tier requires known browser channels')
    if set(policy['chrome_for_testing']) - set(manifest['chrome_for_testing']['versions']):
        raise ValueError('The core tier requires known Chrome for Testing versions')
    if not policy['native'] or set(policy['native']) - set(manifest['native']):
        raise ValueError('The core tier requires known native products')
    for product, versions in policy['native'].items():
        if not versions or set(versions) - set(manifest['native'][product]):
            raise ValueError(f'The core tier requires known {product} versions')
    return {'playwright': playwright, 'profiles': set(profiles),
            'channels': set(policy['channels']),
            'chrome_for_testing': set(policy['chrome_for_testing']),
            'native': {product: set(versions) for product, versions in policy['native'].items()}}


def keeps_core(row, platforms, policy):
    """Report whether one expanded row belongs to the reviewed core tier.

    A comparison or variant clone is never core: it copies another platform or
    a diagnostic renderer mode, so the full tier collects it instead.
    """
    if row['os'] not in platforms or 'renderer_visibility' in row:
        return False
    if 'product' in row:
        return row['version'] in policy['native'].get(row['product'], set())
    if row['profile'] not in policy['profiles']:
        return False
    if row['channel']:
        return row['channel'] in policy['channels']
    if row['cft']:
        return row['cft'] in policy['chrome_for_testing']
    return row['playwright'] == policy['playwright']


def expand(manifest, tier='full'):
    if tier not in TIERS:
        raise ValueError(f'Unknown acceptance tier: {tier}')
    browser, native = [], []
    current = manifest['current_playwright']
    oldest_firefox = min(int(toolchain['browsers']['firefox']['version'].split('.')[0])
                         for toolchain in manifest['playwright'].values())

    def priority(row):
        if row['os'].startswith('macos-') and (
                row.get('product') == 'waterfox' or row.get('version', '').endswith('esr') or
                (row.get('engine') == 'firefox' and int(row['major']) == oldest_firefox)):
            return 0
        if row['os'].startswith('windows-') and row.get('engine') == 'webkit':
            return 1
        if row.get('profile', 'desktop') != 'desktop':
            return 2
        return 3

    for os in manifest['platforms']:
        for playwright, toolchain in manifest['playwright'].items():
            for engine, metadata in toolchain['browsers'].items():
                browser.append(dict(os=os, engine=engine, playwright=playwright,
                                    profile='desktop', channel='', cft='',
                                    major=metadata['version'].split('.')[0], browser_version=metadata['version'],
                                    id=f'{engine}-{metadata["version"]}-pw{playwright}-desktop'))
        for channel in manifest['channels']:
            browser.append(dict(os=os, engine='chromium', playwright=current,
                                profile='desktop', channel=channel, cft='', major='', browser_version='',
                                id=f'{channel}-desktop'))
        for engine in manifest['touch_engines']:
            metadata = manifest['playwright'][current]['browsers'][engine]
            for profile in manifest['touch_profiles']:
                browser.append(dict(os=os, engine=engine, playwright=current,
                                    profile=profile, channel='', cft='',
                                    major=metadata['version'].split('.')[0], browser_version=metadata['version'],
                                    id=f'{engine}-{metadata["version"]}-pw{current}-{profile}'))
        for version in manifest['chrome_for_testing']['versions']:
            browser.append(dict(os=os, engine='chromium', playwright=current,
                                profile='desktop', channel='', cft=version,
                                major=version.split('.')[0], browser_version=version, id=f'chrome-for-testing-{version}-desktop'))
        for product, versions in manifest['native'].items():
            for version in versions:
                native.append(dict(os=os, product=product, version=version,
                                   id=f'{product}-{version}'))
    matrices = {'browser': browser, 'native': native}
    for os, targets in manifest.get('additional_targets', {}).items():
        source = targets['source_platform']
        if source not in manifest['platforms'] or os in manifest['platforms']:
            raise ValueError('Additional targets require a known source and a distinct platform')
        if (targets['system'] != manifest['platforms'][source]['system'] or
                targets['architecture'] not in ('x64', 'arm64')):
            raise ValueError('Additional target platform metadata is invalid')
        if not targets.get('browser') and not targets.get('native'):
            raise ValueError('Additional platforms must name explicit targets')
        for name, rows in matrices.items():
            for target in targets.get(name, []):
                matches = [row for row in rows if row['os'] == source and row['id'] == target]
                if len(matches) != 1:
                    raise ValueError(f'Unknown or ambiguous additional {name} target: {target}')
                rows.append({**matches[0], 'os': os})
    for variant in manifest.get('native_variants', []):
        if (set(variant) != {'os', 'source_id', 'renderer_visibility'} or
                variant['renderer_visibility'] != 'masked'):
            raise ValueError('Native variants require explicit masked renderer visibility')
        matches = [row for row in native if row['os'] == variant['os'] and row['id'] == variant['source_id']]
        if len(matches) != 1 or 'renderer_visibility' in matches[0]:
            raise ValueError('Native variant requires one original source row')
        native.append({**matches[0], 'id': variant['source_id'] + '-masked-renderer',
                       'renderer_visibility': variant['renderer_visibility']})
    if tier == 'core':
        policy = core_policy(manifest)
        platforms = set(manifest['platforms'])
        for rows in matrices.values():
            rows[:] = [row for row in rows if keeps_core(row, platforms, policy)]
        if not browser or not native:
            raise ValueError('The core tier cannot be empty')
    for rows in matrices.values():
        identities = {(row['os'], row['id']) for row in rows}
        if len(identities) != len(rows) or not 1 <= len(rows) <= 256:
            raise ValueError('Matrix must have unique rows within the GitHub job limit')
        # Reach every native OS early instead of spending the first batch on Linux.
        targets = {}
        for row in rows:
            targets.setdefault(row['id'], []).append(row)
        rows[:] = [row for target in targets.values() for row in target]
        # Diagnose known legacy-Gecko, Windows WebKit, and touch risks early.
        # Stable sorting preserves OS rotation within every priority group.
        rows.sort(key=priority)
    return {'browser': {'include': browser}, 'native': {'include': native}}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tier', choices=TIERS, default='full',
                        help='Reviewed coverage tier to expand (default: full)')
    parser.add_argument('--github-output', type=Path)
    args = parser.parse_args()
    matrices = expand(load_manifest(), args.tier)
    if args.github_output:
        with args.github_output.open('a', encoding='utf-8') as output:
            for name, matrix in matrices.items():
                output.write(f'{name}={json.dumps(matrix, separators=(",", ":"))}\n')
    print(json.dumps(matrices, indent=2))
