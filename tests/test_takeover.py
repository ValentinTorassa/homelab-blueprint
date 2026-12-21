"""takeover.sh: which secrets bundle it restores, and what it needs to do that.

The script is sourced, so its functions run without root and without AWS: aws,
gpg, install and getent are fakes on PATH that record every call. The fake gpg
passes its input through, so a .gpg fixture is just a tar.gz.
"""
import hashlib
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

STANDBY = Path(__file__).resolve().parents[1] / 'standby'
TAKEOVER = STANDBY / 'takeover.sh'

FAKES = {
    'aws': """#!/usr/bin/env bash
printf 'aws %s\\n' "$*" >> "$FAKE_CALLS"
case "$1 $2" in
  's3 ls') cat "$FAKE_LISTING" ;;
  's3 cp') cp "$FAKE_BUCKET/${3#s3://*/}" "$4" ;;
  *) exit 1 ;;
esac
""",
    'gpg': """#!/usr/bin/env bash
printf 'gpg %s\\n' "$*" >> "$FAKE_CALLS"
cat "${@: -1}"
""",
    'install': """#!/usr/bin/env bash
printf 'install %s\\n' "$*" >> "$FAKE_CALLS"
""",
    'getent': """#!/usr/bin/env bash
printf 'svc:x:999:999::%s:/usr/sbin/nologin\\n' "$FAKE_HOME"
""",
}


def listing(*names):
    """What `aws s3 ls s3://<bucket>/bundles/secrets/` prints."""
    lines = ['                           PRE archive/']
    lines += [f'2026-01-06 03:45:00       2048 {name}' for name in names]
    return '\n'.join(lines) + '\n'


class TakeoverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.bin, self.bucket, self.stage, self.apps, self.home = (
            self.root / d for d in ('bin', 'bucket', 'stage', 'apps', 'home'))
        for d in (self.bin, self.bucket / 'bundles' / 'secrets', self.stage):
            d.mkdir(parents=True)
        for name, body in FAKES.items():
            (self.bin / name).write_text(body)
            (self.bin / name).chmod(0o755)
        self.calls, self.listing = self.root / 'calls', self.root / 'listing'
        self.pass_file = self.root / 'offsite.pass'

    def env(self, dry=0, pass_file=''):
        env = dict(os.environ, PATH=f'{self.bin}{os.pathsep}{os.environ["PATH"]}',
                   FAKE_CALLS=str(self.calls), FAKE_LISTING=str(self.listing),
                   FAKE_BUCKET=str(self.bucket), FAKE_HOME=str(self.home),
                   T_STAGE=str(self.stage), T_APPS=str(self.apps), T_DRY=str(dry),
                   T_PASS=str(pass_file))
        for name in ('BUCKET', 'REGION'):
            env.pop(name, None)
        return env

    def bash(self, snippet, stdin='', dry=0, pass_file=''):
        script = ('source "$1"\n'
                  'STAGE=$T_STAGE APPS=$T_APPS DRY=$T_DRY PASS_FILE=$T_PASS\n' + snippet)
        return subprocess.run(['bash', '-c', script, 'test', str(TAKEOVER)], input=stdin,
                              capture_output=True, text=True, env=self.env(dry, pass_file),
                              timeout=60)

    def pick(self, *names):
        proc = self.bash('pick_secrets_bundle', stdin=listing(*names))
        return proc.returncode, proc.stdout.strip()

    def choose_and_restore(self, *names, dry=0, pass_file=''):
        """The two calls a run makes, in the same order, against a bucket listing."""
        self.listing.write_text(listing(*names))
        return self.bash('choose_secrets_bundle\nrestore_secrets "$SECRETS_BUNDLE"',
                         dry=dry, pass_file=pass_file)

    def put(self, name, content=None):
        """A secrets bundle in the fake bucket: one service's .env and a tunnel credential."""
        dest = self.bucket / 'bundles' / 'secrets' / name
        if content is not None:
            dest.write_bytes(content)
            return
        src = self.root / 'src'
        (src / 'secrets' / 'env' / 'app-a').mkdir(parents=True, exist_ok=True)
        (src / 'secrets' / 'env' / 'app-a' / '.env').write_text('TOKEN=not-real\n')
        (src / 'secrets' / 'tunnel').mkdir(parents=True, exist_ok=True)
        (src / 'secrets' / 'tunnel' / 'tunnel.json').write_text('{}\n')
        with tarfile.open(dest, 'w:gz') as tar:
            tar.add(src / 'secrets', arcname='secrets')

    def staged(self):
        return sorted(p.name for p in self.stage.iterdir())

    def calls_made(self):
        return self.calls.read_text() if self.calls.exists() else ''

    # -- which bundle ---------------------------------------------------------------

    def test_newest_date_wins(self):
        self.assertEqual(self.pick('2026-01-04.tar.gz.gpg', '2026-01-05.tar.gz', '2026-01-06.tar.gz'),
                         (0, '2026-01-06.tar.gz'))
        # The date comes first: a newer encrypted bundle beats an older plain one.
        self.assertEqual(self.pick('2026-01-05.tar.gz', '2026-01-06.tar.gz.gpg'),
                         (0, '2026-01-06.tar.gz.gpg'))

    def test_same_date_prefers_the_plain_bundle(self):
        for names in (('2026-01-06.tar.gz', '2026-01-06.tar.gz.gpg'),
                      ('2026-01-06.tar.gz.gpg', '2026-01-06.tar.gz')):
            with self.subTest(names=names):
                self.assertEqual(self.pick(*names), (0, '2026-01-06.tar.gz'))

    def test_any_dated_tar_gz_counts_as_plain(self):
        # S3 lists this name before the .gpg one, so "the last name" would be the encrypted form.
        self.assertEqual(self.pick('2026-01-04.bundle.tar.gz', '2026-01-04.tar.gz.gpg'),
                         (0, '2026-01-04.bundle.tar.gz'))
        self.assertEqual(self.pick('2026-01-03.tar.gz.gpg', '2026-01-04.bundle.tar.gz',
                                   '2026-01-04.tar.gz.gpg'),
                         (0, '2026-01-04.bundle.tar.gz'))

    def test_names_that_do_not_start_with_a_date_are_ignored(self):
        self.assertEqual(self.pick('2026-01-04.tar.gz.gpg', 'latest.tar.gz', 'secrets.tar.gz',
                                   'x2026-01-09.tar.gz', '2026-01-09.sha256'),
                         (0, '2026-01-04.tar.gz.gpg'))
        self.assertEqual(self.pick('latest.tar.gz', 'secrets.tar.gz.gpg'), (1, ''))
        self.assertEqual(self.pick(), (1, ''))

    # -- what the choice needs --------------------------------------------------------

    def test_an_encrypted_choice_without_pass_file_is_refused_before_anything_else(self):
        self.put('2026-01-05.tar.gz')
        self.put('2026-01-06.tar.gz.gpg')
        for pass_file in ('', self.pass_file):         # missing, then empty
            with self.subTest(pass_file=pass_file):
                self.pass_file.write_text('')
                self.calls.unlink(missing_ok=True)
                proc = self.choose_and_restore('2026-01-05.tar.gz', '2026-01-06.tar.gz.gpg',
                                               pass_file=pass_file)
                self.assertEqual(proc.returncode, 2)
                self.assertIn('2026-01-06.tar.gz.gpg is encrypted (gpg)', proc.stderr)
                self.assertIn('--pass-file', proc.stderr)
                self.assertEqual(self.calls_made(),
                                 'aws s3 ls s3://example-offsite-bucket/bundles/secrets/ --region us-east-1\n')
                self.assertEqual(self.staged(), [])

    def test_no_bundle_at_all_stops_the_run(self):
        proc = self.choose_and_restore('latest.tar.gz')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('no secrets bundle', proc.stderr)
        self.assertNotIn(' cp ', self.calls_made())

    def test_dry_run_names_the_bundle_and_extracts_nothing(self):
        for bundle, form in (('2026-01-06.tar.gz', 'plain'),
                             ('2026-01-06.tar.gz.gpg', 'encrypted, gpg: a real takeover needs --pass-file')):
            with self.subTest(bundle=bundle):
                self.put(bundle)
                self.calls.unlink(missing_ok=True)
                proc = self.choose_and_restore(bundle, dry=1)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f'secrets bundle: {bundle} ({form})', proc.stdout)
                self.assertIn(f'dry run: not downloading or unpacking {bundle}', proc.stdout)
                self.assertEqual(self.calls_made().splitlines(),
                                 ['aws s3 ls s3://example-offsite-bucket/bundles/secrets/ --region us-east-1'])
                self.assertEqual(self.staged(), [])

    # -- restoring it -----------------------------------------------------------------

    def test_a_plain_bundle_is_unpacked_and_its_archive_removed(self):
        self.put('2026-01-06.tar.gz')
        proc = self.choose_and_restore('2026-01-05.tar.gz.gpg', '2026-01-06.tar.gz')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('secrets bundle: 2026-01-06.tar.gz (plain)', proc.stdout)
        self.assertEqual(self.staged(), ['secrets'])
        self.assertEqual((self.stage / 'secrets' / 'env' / 'app-a' / '.env').read_text(), 'TOKEN=not-real\n')
        calls = self.calls_made()
        self.assertIn('aws s3 cp s3://example-offsite-bucket/bundles/secrets/2026-01-06.tar.gz '
                      f'{self.stage}/secrets.tar.gz --region us-east-1', calls)
        self.assertNotIn('gpg', calls)
        self.assertIn(f'install -D -o svc -g svc -m 600 {self.stage}/secrets/env/./app-a/.env '
                      f'{self.apps}/app-a/.env', calls)
        self.assertIn(f'install -o svc -g svc -m 600 {self.stage}/secrets/tunnel/tunnel.json '
                      f'{self.home}/.cloudflared/', calls)
        self.assertIn('restored app-a/.env', proc.stdout)

    def test_an_encrypted_bundle_is_decrypted_with_the_pass_file(self):
        self.put('2026-01-06.tar.gz.gpg')
        self.pass_file.write_text('correct horse battery staple\n')
        proc = self.choose_and_restore('2026-01-06.tar.gz.gpg', pass_file=self.pass_file)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('secrets bundle: 2026-01-06.tar.gz.gpg (encrypted, gpg)', proc.stdout)
        self.assertIn(f'gpg --batch --yes --passphrase-file {self.pass_file} -d {self.stage}/secrets.tar.gz.gpg',
                      self.calls_made())
        self.assertEqual(self.staged(), ['secrets'])
        self.assertTrue((self.stage / 'secrets' / 'env' / 'app-a' / '.env').is_file())

    def test_a_bundle_that_does_not_unpack_leaves_no_archive(self):
        self.put('2026-01-06.tar.gz', content=b'not a tarball')
        proc = self.choose_and_restore('2026-01-06.tar.gz')
        self.assertNotEqual(proc.returncode, 0)
        self.assertNotIn('secrets.tar.gz', self.staged())
        self.assertNotIn('install', self.calls_made())

    # -- a data bundle ----------------------------------------------------------------

    def bundle(self, name='2026-01-06.tar', sums=True, tamper=False, cut=0):
        """A family's bundle, as an offsite job ships it: a tar of one snapshot directory."""
        snap = self.root / 'src-app-a' / '2026-01-06_02-30-00'
        (snap / 'data').mkdir(parents=True, exist_ok=True)
        (snap / 'data' / 'app.db').write_bytes(b'rows' * 5000)
        (snap / 'data' / 'notes.txt').write_text('hello\n')
        (snap / 'SHA256SUMS').unlink(missing_ok=True)
        if sums:
            files = sorted(p for p in snap.rglob('*') if p.is_file())
            (snap / 'SHA256SUMS').write_text(''.join(
                f'{hashlib.sha256(p.read_bytes()).hexdigest()}  ./{p.relative_to(snap)}\n' for p in files))
        if tamper:
            (snap / 'data' / 'notes.txt').write_text('HELLO\n')
        dest = self.bucket / 'bundles' / 'app-a' / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(dest, 'w') as tar:
            tar.add(snap, arcname=snap.name)
        if cut:
            dest.write_bytes(dest.read_bytes()[:-cut])
        return name

    def pull(self, name):
        """Step 1 for one family, under the same `set -e` as a real run."""
        return self.bash(f'pull_family app-a {name}\necho "went on with ${{SNAPSHOT##*/}}"')

    def test_a_good_bundle_is_unpacked_and_its_archive_removed(self):
        proc = self.pull(self.bundle())
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('went on with 2026-01-06_02-30-00', proc.stdout)
        self.assertEqual([p.name for p in (self.stage / 'app-a').iterdir()], ['2026-01-06_02-30-00'])

    def test_a_damaged_bundle_stops_the_run(self):
        for why, kwargs in (('does not unpack', {'cut': 15000}),
                            ('do not match SHA256SUMS', {'tamper': True})):
            with self.subTest(why=why):
                proc = self.pull(self.bundle(**kwargs))
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('bundles/app-a/2026-01-06.tar is damaged', proc.stderr)
                self.assertIn(why, proc.stderr)
                self.assertNotIn('went on', proc.stdout)

    def test_a_bundle_without_sums_is_used_but_said(self):
        proc = self.pull(self.bundle(sums=False))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('contents not verified', proc.stdout)

    # -- the script itself -----------------------------------------------------------

    @unittest.skipIf(os.geteuid() == 0, 'as root it would go on to a real dry run')
    def test_run_directly_it_still_refuses_without_root(self):
        proc = subprocess.run(['bash', str(TAKEOVER), '--dry-run'], capture_output=True, text=True,
                              env=self.env(), timeout=60)
        self.assertEqual(proc.returncode, 2)
        self.assertIn('run as root', proc.stderr)
        self.assertEqual(self.calls_made(), '')

    def test_the_drill_still_refuses_a_pass_file(self):
        for args in (['--pass-file', '/root/offsite.pass'], ['--pass-file=/root/offsite.pass']):
            with self.subTest(args=args):
                proc = subprocess.run(['bash', str(STANDBY / 'takeover-drill.sh'), *args],
                                      capture_output=True, text=True, env=self.env(), timeout=60)
                self.assertEqual(proc.returncode, 2)
                self.assertIn('refused', proc.stderr)
                self.assertEqual(self.calls_made(), '')


if __name__ == '__main__':
    unittest.main()
