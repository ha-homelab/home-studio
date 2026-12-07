"""Run the bundled CPU regressions from a real ZIP, outside the source checkout."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

import package_release as packaging


class SourceReplayTests(unittest.TestCase):
    def test_extracted_cpu_commands_and_reviewed_binary_seeds(self):
        node = shutil.which('node')
        self.assertIsNotNone(node, 'Source replay requires Node.js, as configured in package.yml')
        with tempfile.TemporaryDirectory(prefix='home-studio-replay-') as temporary:
            work = Path(temporary)
            archive = packaging.package(packaging.ROOT, work / 'dist', 'a' * 40)
            with zipfile.ZipFile(archive) as contents:
                contents.extractall(work / 'extracted')
            source = work / 'extracted/home-studio'
            self.assertFalse((source / '.git').exists())
            self.assertFalse((source / 'node_modules').exists())
            self.assertTrue((source / 'scripts/test-viewer-runtime-upgrade.cjs').is_file(),
                            'The distributed source must include its runtime-upgrade browser acceptance test')
            # Load the tour browser helpers from the distributed entry point,
            # without starting Playwright or relying on checkout-only files.
            result = subprocess.run([node, '-e', """
                const assert = require('node:assert/strict');
                const {createRequire} = require('node:module');
                const fromTour = createRequire(require('node:path').resolve('scripts/test-camera-tour-browser.cjs'));
                assert.equal(typeof fromTour('./test-camera-tour-native-downloads.cjs').checkNativeTourDownloads, 'function');
                assert.equal(typeof fromTour('./camera-tour-video-check.cjs').decodeVideo, 'function');
                assert.equal(typeof fromTour('./test-camera-tour-video-check.cjs').checkVideoDecoder, 'function');
            """], cwd=source, capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            replay = sorted(path.relative_to(source).as_posix()
                            for path in (source / 'fuzz').glob('*.test.mjs'))
            self.assertEqual(replay, ['fuzz/project-validation.test.mjs', 'fuzz/wall-geometry.test.mjs'])
            commands = [['scripts/test-climate-state.cjs', 'scripts/test-marker-motion.cjs', 'scripts/test-device-effects.cjs', 'scripts/test-fixture-animation.cjs'], ['scripts/test-planner-navigation.cjs'], ['scripts/test-draft-storage.mjs'], ['scripts/test-onboarding.mjs'], ['scripts/test-ai-draft.mjs'], replay, ['scripts/test-browser-stability-diagnostics.cjs'], ['scripts/test-unlit-architectural-walls.cjs'], ['scripts/test-flat-editor-floors.cjs'], ['scripts/test-wall-outline-materials.cjs'], ['scripts/test-light-state.cjs'],
                        ['scripts/test-tv-screen.cjs'], ['scripts/test-media-preview.cjs'], ['scripts/test-media-artwork-host.cjs'], ['scripts/test-media-command-host.cjs'], ['scripts/test-vacuum-position-host.cjs'], ['scripts/test-panel-cover-state.cjs'], ['scripts/test-curtain-tilt-only.cjs'], ['scripts/test-wall-motion.cjs'], ['scripts/test-home-render-budget.cjs'], ['scripts/test-render-lifecycle.cjs'], ['scripts/test-pointer-ownership.cjs'], ['scripts/test-planner-render-budget.cjs'],
                        ['scripts/test-viewer-geometry-context.cjs'], ['scripts/test-viewer-texture-context.cjs'], ['scripts/test-native-draw-diagnostic.cjs'], ['scripts/test-native-viewer-programs.cjs'], ['scripts/test-neighborhood-visibility.cjs'], ['scripts/test-viewer-startup.cjs'], ['scripts/test-interaction-render.cjs'], ['scripts/test-glass-wall-program.cjs'],
                        ['scripts/test-zero-point-block.cjs'], ['scripts/test-point-decay-two.cjs'], ['scripts/test-cached-shadow-transmission.cjs'], ['scripts/test-literal-lambert-directional.cjs'], ['scripts/test-fallback-shared-program.cjs'],
                        ['scripts/test-point-texture-current.cjs'], ['scripts/test-point-run-texture.cjs'], ['scripts/test-static-geometry-atlas.cjs'], ['scripts/test-point-signal-texture.cjs'], ['scripts/test-signal-texture-decay-two.cjs'], ['scripts/test-literal-lambert-point-body.cjs'], ['scripts/test-scalar-shadow-point.cjs'], ['scripts/test-scalar-indirect-lambert.cjs'], ['scripts/test-direct-shadow-uniforms.cjs'], ['scripts/test-scalar-lambert-accumulators.cjs']]
            commands.extend([['scripts/test-site-model.mjs'], ['scripts/test-ai-site.mjs'], ['scripts/test-site-map-underlay.mjs'],
                             ['scripts/test-camera-tour.mjs', 'scripts/test-camera-tour-recording.mjs',
                              'scripts/test-camera-tour-session-contract.mjs', 'scripts/test-camera-tour-hosts.cjs']])
            for paths in commands:
                with self.subTest(command=['node', '--test', *paths]):
                    result = subprocess.run([node, '--test', *paths], cwd=source,
                                            capture_output=True, text=True, timeout=60)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            result = subprocess.run([node, '--test', 'scripts/test-device-onboarding.mjs'], cwd=source,
                                    capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            for script in ('scripts/test-ai-companion.py', 'scripts/test-native-draw-diagnostic.py', 'scripts/test-intel-macos-ci.py', 'scripts/test-ubuntu-apt.py', 'scripts/test-waterfox-tooling.py', 'scripts/test-site-calibration.py', 'scripts/test-runtime-upgrade.py', 'scripts/test-viewer-locales.py', 'scripts/test-ha-neighborhood.py'):
                result = subprocess.run([sys.executable, script], cwd=source,
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            # Binary corpus support must never become an unchecked archive inlet.
            for name, expected in packaging.public_site.BINARY_REPLAY_SEEDS.items():
                path = source / name
                self.assertEqual(path.read_bytes(), expected)
                path.write_bytes(b'unreviewed replacement')
                with self.assertRaisesRegex(ValueError, 'Unexpected binary replay seed'):
                    packaging.public_site.validate(source)
                path.write_bytes(expected)


if __name__ == '__main__':
    unittest.main()
