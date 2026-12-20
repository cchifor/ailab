"""pi-web's live browser suite (scripts/browser/pi-web/) runs @playwright/test inside the mcr.microsoft.com/playwright
image. The npm package launches the browser builds of its own version, and the image ships the builds of its tag, so
the two must name the same version. renovate.json groups their updates; this is the hard check behind that rule, for
any change that moves only one of them (a split Renovate run, a hand bump, a lockfile refresh).
"""
import json
import pathlib
import re
import unittest

REPO = pathlib.Path(__file__).resolve().parents[2]
SUITE = REPO / 'scripts' / 'browser' / 'pi-web'
PACKAGES = {'mcr.microsoft.com/playwright', '@playwright/test'}
FROM_RE = re.compile(
    r'(?m)^FROM\s+mcr\.microsoft\.com/playwright:v(\d+\.\d+\.\d+)-[a-z]+(?:@sha256:[0-9a-f]{64})?\s*$')


def image_version():
    tags = FROM_RE.findall((SUITE / 'Dockerfile').read_text(encoding='utf-8'))
    if len(tags) != 1:
        raise AssertionError('expected one `FROM mcr.microsoft.com/playwright:v<x.y.z>-<distro>` line, found %d' % len(tags))
    return tags[0]


class PiWebPlaywrightVersionsTest(unittest.TestCase):
    def test_package_json_pins_the_image_version_exactly(self):
        pkg = json.loads((SUITE / 'package.json').read_text(encoding='utf-8'))
        spec = pkg['devDependencies']['@playwright/test']
        self.assertRegex(spec, r'^\d+\.\d+\.\d+$', 'a range would let npm resolve a version the image does not ship')
        self.assertEqual(spec, image_version())

    def test_lockfile_resolves_the_image_version(self):
        lock = json.loads((SUITE / 'package-lock.json').read_text(encoding='utf-8'))
        for name in ('@playwright/test', 'playwright', 'playwright-core'):
            with self.subTest(package=name):
                self.assertEqual(lock['packages']['node_modules/' + name]['version'], image_version())

    def test_renovate_moves_both_in_one_pr(self):
        rules = json.loads((REPO / 'renovate.json').read_text(encoding='utf-8'))['packageRules']
        group = [r for r in rules if set(r.get('matchPackageNames', [])) == PACKAGES]
        self.assertEqual(len(group), 1, 'one packageRule must name exactly the image and the npm package')
        rule = group[0]
        self.assertEqual(rule.get('matchFileNames'), ['scripts/browser/pi-web/**'])
        self.assertTrue(rule.get('groupName'))
        self.assertEqual(rule.get('minimumGroupSize'), 2)
        # Later rules win in Renovate: none after it may name either package (and so regroup or split them).
        for later in rules[rules.index(rule) + 1:]:
            self.assertFalse(PACKAGES & set(later.get('matchPackageNames', [])), later.get('description', '')[:80])


if __name__ == '__main__':
    unittest.main()
