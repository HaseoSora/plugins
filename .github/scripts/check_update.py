"""Decides whether a pull request is a plugin update that its owner may merge without a maintainer.

Reads the pull request through the API and never runs anything from it. Exit 1 means the author has to fix something.
"""
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse

REPO = 'dotChaosGate/plugins'
DOWNLOAD = 'https://github.com/%s/releases/download/plugins/' % REPO
MANIFEST = re.compile(r'submissions/([A-Za-z0-9._-]+)/manifest\.json')
SOURCE = re.compile(r'https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?')
VERSION = re.compile(r'[0-9]{1,9}(\.[0-9]{1,9}){1,3}')
MAY_CHANGE = ('Commit', 'Changelog')
MAX_CHANGELOG = 2000


class Review(Exception):
    """A maintainer has to look at it."""


class Refused(Exception):
    """The author has to fix it."""


def no_repeats(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError('a key is repeated')
    return out


def parse(text, what):
    try:
        data = json.loads(text, object_pairs_hook=no_repeats)
    except ValueError as e:
        raise Refused('%s is not valid JSON: %s' % (what, e))
    if not isinstance(data, dict):
        raise Refused('%s must be a JSON object.' % what)
    return data


def version(text):
    if not isinstance(text, str) or not VERSION.fullmatch(text):
        raise Refused('Version "%s" must be like 1.2.3.' % text)
    return tuple(int(x) for x in (text.split('.') + ['0', '0'])[:4])


def decide(author, author_id, owner_ids, files, before_text, after_text, published, source):
    """files: [(path, status)]. owner_ids: {login: number}. published: {name: entry}. source: an object with has_commit() and read()."""
    if len(files) != 1 or files[0][1] != 'modified' or not MANIFEST.fullmatch(files[0][0]) or before_text is None:
        raise Review('This is not an update of one published manifest.')
    folder = MANIFEST.fullmatch(files[0][0]).group(1)
    before = parse(before_text, 'manifest.json on main')
    if author.lower() not in [x.lower() for x in before['Owners']]:
        raise Review('%s is not in Owners of %s.' % (author, folder))
    # A login can be given up and taken by someone else, the number cannot.
    if author_id is None or owner_ids.get(author.lower()) != author_id:
        raise Review('The account number of %s is not the one in owner_ids.json.' % author)
    after = parse(after_text, 'manifest.json')
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    locked = [k for k in changed if k not in MAY_CHANGE]
    if locked:
        raise Review('%s changed.' % ', '.join(locked))
    name = before['InternalName']
    if name != folder or name not in published:
        raise Review('%s has no published version yet.' % folder)

    commit, changelog = after.get('Commit'), after.get('Changelog')
    if 'Commit' not in changed:
        raise Refused('Commit did not change.')
    if not isinstance(commit, str) or not re.fullmatch('[0-9a-f]{40}', commit):
        raise Refused('Commit must be the full 40 character hash.')
    if not isinstance(changelog, str) or not changelog.strip() or len(changelog) > MAX_CHANGELOG:
        raise Refused('Changelog must have 1 to %d characters.' % MAX_CHANGELOG)
    if not source.has_commit(commit):
        raise Refused('Commit %s is not on a branch or tag of %s.' % (commit, before['Repository']))
    text = source.read(commit, posixpath.join(posixpath.dirname(before['Project']), 'plugin.json'))
    if text is None:
        raise Refused('There is no plugin.json next to %s at that commit.' % before['Project'])
    plugin = parse(text, 'plugin.json')
    if plugin.get('InternalName') != name:
        raise Refused('InternalName in plugin.json is not %s.' % name)
    if version(plugin.get('Version')) <= version(published[name]['Version']):
        raise Refused('Version %s in plugin.json must be higher than the published %s.' % (plugin['Version'], published[name]['Version']))
    for key in ('Name', 'Author'):
        if (plugin.get(key) or '') != published[name][key]:
            raise Review('%s in plugin.json changed.' % key)
    return {'name': name, 'version': plugin['Version'], 'repository': before['Repository'], 'project': before['Project'],
            'commit': commit, 'previous': before['Commit']}


class Source:
    def __init__(self, url, folder):
        if not SOURCE.fullmatch(url):
            raise Review('Repository is not a GitHub address.')
        self.git_dir = folder
        subprocess.run(['git', 'clone', '-q', '--bare', url, folder], check=True, env=dict(os.environ, GIT_TERMINAL_PROMPT='0'))

    def git(self, *args):
        return subprocess.run(['git', '-C', self.git_dir, *args], capture_output=True)

    # GitHub also serves commits of forks under the parent's address, so the commit has to be reachable from a ref here.
    def has_commit(self, commit):
        r = self.git('for-each-ref', '--contains', commit, '--format=%(refname)', 'refs/heads', 'refs/tags')
        return r.returncode == 0 and bool(r.stdout.strip())

    def read(self, commit, path):
        r = self.git('show', '%s:%s' % (commit, path))
        return r.stdout.decode('utf-8-sig', 'replace') if r.returncode == 0 else None


def api(path, raw=False):
    accept = 'application/vnd.github.raw+json' if raw else 'application/vnd.github+json'
    r = subprocess.run(['gh', 'api', 'repos/%s/%s' % (REPO, path), '-H', 'Accept: ' + accept], capture_output=True)
    if r.returncode:
        if b'HTTP 404' in r.stderr:
            return None
        sys.exit(r.stderr.decode(errors='replace'))
    text = r.stdout.decode('utf-8-sig')
    return text if raw else json.loads(text)


def fetch(name):
    """A published file, or None when it does not exist."""
    r = subprocess.run(['curl', '-sSL', '--retry', '3', '-H', 'Cache-Control: no-cache', '-w', '%{stderr}%{http_code}', '-o', '-',
                        '%s%s?t=%d' % (DOWNLOAD, urllib.parse.quote(name), time.time_ns())], capture_output=True)
    code = r.stderr.decode(errors='replace')[-3:]
    if r.returncode or code not in ('200', '404'):
        raise RuntimeError('%s could not be read (%s)' % (name, r.stderr.decode(errors='replace')[-200:]))
    return r.stdout if code == '200' else None


def entries(data):
    return {p['InternalName']: p for p in json.loads(data.decode('utf-8-sig'))['Plugins']} if data else {}


def published_entries():
    """The main list, each plugin with the higher version of the main and the updates list."""
    main, updates = entries(fetch('pluginmaster.json')), entries(fetch('pluginmaster-updates.json'))
    if not main:
        raise RuntimeError('the plugin list is missing')
    for name, entry in updates.items():
        if name in main and version(entry['Version']) > version(main[name]['Version']):
            main[name] = dict(main[name], Version=entry['Version'])
    return main


def report(line, result=None):
    line = ' '.join(line.split())
    print(line)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    if os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as f:
            f.write('auto=%s\n' % ('true' if result else 'false'))
            for key, value in (result or {}).items():
                f.write('%s=%s\n' % (key, value))


def check(sha, author, author_id):
    # Compared by hash, so a push during the check cannot swap the files; the merge names the same hash.
    files = [(f['filename'], f['status']) for f in api('compare/main...' + sha)['files']]
    path = files[0][0] if files else ''
    known = len(files) == 1 and MANIFEST.fullmatch(path)
    before = api('contents/%s?ref=main' % urllib.parse.quote(path), raw=True) if known else None
    after = api('contents/%s?ref=%s' % (urllib.parse.quote(path), sha), raw=True) if known else None
    owner_ids = json.loads(api('contents/.github/owner_ids.json?ref=main', raw=True) or '{}')
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        source = Source(json.loads(before)['Repository'], os.path.join(tmp, 'source.git')) if before else None
        return decide(author, author_id, owner_ids, files, before, after, published_entries(), source)


def merge(sha, run_id):
    """Merges the open pull request at this hash when the check passes here too and that run built it."""
    built = [j for j in api('actions/runs/%s/jobs' % run_id)['jobs'] if j['name'] == 'build' and j['conclusion'] == 'success']
    if not built:
        return report('Waits for a maintainer. Nothing was built.')
    for pr in api('pulls?state=open&base=main&per_page=100'):
        if pr['head']['sha'] != sha or pr['draft']:
            continue
        try:
            result = check(sha, pr['user']['login'], pr['user']['id'])
        except (Review, Refused) as e:
            report('#%d is not merged. %s' % (pr['number'], e))
            continue
        put_merge(pr['number'], sha, 'Merge %s %s update (#%d)' % (result['name'], result['version'], pr['number']))
        return report('Merged #%d, %s %s.' % (pr['number'], result['name'], result['version']))
    report('No open pull request to merge at %s.' % sha)


# GitHub refuses the merge when the branch is no longer at this hash.
def put_merge(number, sha, title):
    subprocess.run(['gh', 'api', '-X', 'PUT', 'repos/%s/pulls/%d/merge' % (REPO, number), '-f', 'merge_method=merge',
                    '-f', 'sha=' + sha, '-f', 'commit_title=' + title, '-f', 'commit_message='], check=True)


def main():
    sha = os.environ['HEAD_SHA']
    if sys.argv[1:] == ['merge']:
        merge(sha, os.environ['RUN_ID'])
        return 0
    author = os.environ['AUTHOR']
    try:
        result = check(sha, author, int(os.environ['AUTHOR_ID']))
    except Review as e:
        report('Waits for a maintainer. %s' % e)
        return 0
    except Refused as e:
        report('Not merged. %s' % e)
        return 1
    report('%s %s by %s. [Source changes](%s/compare/%s...%s)' % (
        result['name'], result['version'], author, result['repository'], result['previous'], result['commit']), result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
