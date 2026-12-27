"""Signs and publishes merged updates of listed plugins by other authors into pluginmaster-updates.json.

usage: publish_updates.py owed             writes the names that wait to GITHUB_OUTPUT
       publish_updates.py publish <tool>   signs with the chaosgate-sign program, uploads, checks

Compares main with the published lists, so a run that failed is made up for by the next one. Runs nothing from an author.
"""
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import zipfile

import check_update as cu

REPO = cu.REPO
DOWNLOAD = cu.DOWNLOAD
MAIN, UPDATES, TESTING = 'pluginmaster.json', 'pluginmaster-updates.json', 'pluginmaster-testing.json'
OURS = 'chaosgate'
MAX_BUILD = 32 << 20
MAX_UNPACKED = 64 << 20


fetch, entries = cu.fetch, cu.entries


class Skip(Exception):
    """This plugin needs a maintainer; the others go on."""


def gh(*args):
    r = subprocess.run(['gh', *args], capture_output=True)
    if r.returncode:
        raise RuntimeError('gh %s: %s' % (' '.join(args[:3]), r.stderr.decode(errors='replace')[-500:]))
    return r.stdout


def sha(data):
    return hashlib.sha256(data).hexdigest()


def foreign(entry):
    return entry['Author'].strip().lower() not in ('', OURS)


def find_owed(main, updates, manifests, plugin_at):
    """[(name, version, manifest)] of the listed plugins by others whose merged version is above both lists."""
    owed = []
    for name in sorted(manifests):
        if name not in main or not foreign(main[name]):
            continue
        try:
            plugin = plugin_at(manifests[name])
        except (Exception, SystemExit) as e:
            cu.report('%s could not be checked: %s' % (name, e))
            continue
        if not isinstance(plugin, dict):
            continue
        have = [main[name]['Version']] + ([updates[name]['Version']] if name in updates else [])
        try:
            if cu.version(plugin.get('Version')) > max(cu.version(v) for v in have):
                owed.append((name, plugin['Version'], manifests[name]))
        except cu.Refused as e:
            cu.report('%s: %s' % (name, e))
    return owed


def manifests():
    out = {}
    for d in cu.api('contents/submissions?ref=main'):
        if d['type'] == 'dir':
            text = cu.api('contents/submissions/%s/manifest.json?ref=main' % urllib.parse.quote(d['name']), raw=True)
            if text:
                out[d['name']] = json.loads(text)
    return out


def plugin_at(manifest):
    """plugin.json at the merged commit, or None when it is gone."""
    m = cu.SOURCE.fullmatch(manifest['Repository'])
    if not m:
        return None
    path = posixpath.join(posixpath.dirname(manifest['Project']), 'plugin.json')
    r = subprocess.run(['gh', 'api', 'repos/%s/contents/%s?ref=%s' % (m.group(1), urllib.parse.quote(path), manifest['Commit']),
                        '-H', 'Accept: application/vnd.github.raw+json'], capture_output=True)
    if r.returncode:
        cu.report('%s: plugin.json at %s could not be read.' % (manifest['InternalName'], manifest['Commit']))
        return None
    return json.loads(r.stdout.decode('utf-8-sig'))


def fetch_build(name, version, manifest, target):
    """The build GitHub made for the pull request that brought this commit in."""
    path = 'submissions/%s/manifest.json' % name
    newest = cu.api('commits?sha=main&per_page=1&path=' + urllib.parse.quote(path))[0]['sha']
    prs = [p for p in cu.api('commits/%s/pulls' % newest) if p['merged_at'] and p['base']['ref'] == 'main']
    if len(prs) != 1:
        raise Skip('the manifest changed without a pull request')
    head, number = prs[0]['head']['sha'], prs[0]['number']
    if json.loads(cu.api('contents/%s?ref=%s' % (urllib.parse.quote(path), head), raw=True)) != manifest:
        raise Skip('main and #%d name different builds' % number)
    # A pull request that changes one manifest only ran the workflow of main, so its build is of this plugin alone.
    if [f['filename'] for f in cu.api('pulls/%d/files?per_page=100' % number)] != [path]:
        raise Skip('#%d changed more than the manifest' % number)
    runs = cu.api('actions/workflows/update.yml/runs?event=pull_request&head_sha=%s&status=success&per_page=100' % head)['workflow_runs']
    runs = [r for r in runs if r['head_sha'] == head and r['event'] == 'pull_request' and r['path'].split('@')[0] == '.github/workflows/update.yml']
    # Another pull request with the same commit has a run too, without a build.
    found = [a for r in runs for a in cu.api('actions/runs/%d/artifacts' % r['id'])['artifacts'] if a['name'] == 'plugin' and not a['expired']]
    if not found:
        raise Skip('#%d has no build to download' % number)
    if found[0]['size_in_bytes'] > MAX_BUILD:
        raise Skip('the build is too large')
    data = gh('api', 'repos/%s/actions/artifacts/%d/zip' % (REPO, found[0]['id']))
    if found[0].get('digest') and found[0]['digest'] != 'sha256:' + sha(data):
        raise RuntimeError('the build was damaged on the way')
    packed = target + '.zip'
    with open(packed, 'wb') as f:
        f.write(data)
    unpack(packed, target)
    check_build(target, name, version)


def unpack(packed, target):
    with zipfile.ZipFile(packed) as z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
            raise Skip('the build unpacks too large')
        for i in z.infolist():
            if i.filename.startswith(('/', '\\')) or '..' in re.split(r'[\\/]', i.filename) or ':' in i.filename:
                raise Skip('odd path in the build: ' + i.filename)
        z.extractall(target)


# The author's build files ran on the machine that made the build, so its plugin.json is compared with the source again.
def check_build(folder, name, version):
    with open(os.path.join(folder, 'plugin.json'), encoding='utf-8-sig') as f:
        plugin = json.load(f)
    if not isinstance(plugin, dict):
        raise Skip('plugin.json in the build is not an object')
    if plugin.get('InternalName') != name or plugin.get('Version') != version:
        raise Skip('the build is %s %s, not %s %s' % (plugin.get('InternalName'), plugin.get('Version'), name, version))


def sign(tool, name, version, build, work, before, main):
    """Returns (list, zip) signed over the updates list as it was in before."""
    out = os.path.join(work, 'signed-' + name)
    os.makedirs(out)
    paths = {MAIN: main, UPDATES: before}
    for n, data in paths.items():
        if data:
            with open(os.path.join(out, n), 'wb') as f:
                f.write(data)
    r = subprocess.run([tool, 'pack-update', '--dir', build, '--out', out, '--url', DOWNLOAD.rstrip('/'),
                        '--manifest', os.path.join(out, UPDATES), '--main', os.path.join(out, MAIN)], capture_output=True)
    if r.returncode:
        raise Skip('not signed: ' + (r.stderr + r.stdout).decode(errors='replace').strip()[-300:])
    with open(os.path.join(out, UPDATES), 'rb') as f:
        signed = f.read()
    with open(os.path.join(out, '%s-%s.zip' % (name, version)), 'rb') as f:
        data = f.read()
    old, new = entries(before), entries(signed)
    if any(old.get(n) != new[n] for n in new if n != name) or new[name]['Version'] != version or new[name]['Sha256'] != sha(data):
        raise RuntimeError('the signed list is not the old one with %s %s' % (name, version))
    return signed, data


def upload(work, name, data):
    path = os.path.join(work, name)
    with open(path, 'wb') as f:
        f.write(data)
    # --clobber deletes the old file first, so a failed upload is tried again at once.
    for left in (3, 2, 1, 0):
        try:
            gh('release', 'upload', 'plugins', path, '--repo', REPO, '--clobber')
            break
        except RuntimeError:
            if not left:
                raise
            time.sleep(10)
    for _ in range(12):
        if fetch(name) == data:
            return
        time.sleep(5)
    raise RuntimeError(name + ' was uploaded but comes back different')


def release_text(body, title, version, commit):
    """Moves the plugin's line in the release text to the new version and commit."""
    pat = re.compile(r'^(- %s )\S+( by .*? commit )[0-9a-f]{40}' % re.escape(title), re.M)
    return pat.sub(lambda m: m.group(1) + version + m.group(2) + commit, body)


def publish_one(tool, name, version, manifest, work):
    build = os.path.join(work, 'build-' + name)
    fetch_build(name, version, manifest, build)
    main, before, testing = fetch(MAIN), fetch(UPDATES), fetch(TESTING)
    zip_name = '%s-%s.zip' % (name, version)
    used = [p['DownloadUrl'].rsplit('/', 1)[1] for data in (main, before, testing) for p in entries(data).values()]
    if zip_name in used:
        raise Skip(zip_name + ' already belongs to a list')
    signed, data = sign(tool, name, version, build, work, before, main)
    upload(work, zip_name, data)
    if fetch(UPDATES) != before or fetch(MAIN) != main:
        raise RuntimeError('a list changed meanwhile, the next run tries again')
    upload(work, UPDATES, signed)
    body = json.loads(gh('release', 'view', 'plugins', '--repo', REPO, '--json', 'body'))['body']
    text = os.path.join(work, 'release-text.md')
    with open(text, 'w', encoding='utf-8', newline='\n') as f:
        f.write(release_text(body, entries(signed)[name]['Name'], version, manifest['Commit']))
    gh('release', 'edit', 'plugins', '--repo', REPO, '--notes-file', text)
    cu.report('Published %s %s.' % (name, version))


def main(args):
    owed = find_owed(entries(fetch(MAIN)), entries(fetch(UPDATES)), manifests(), plugin_at)
    if args == ['owed']:
        cu.report('Waiting: %s.' % (', '.join('%s %s' % o[:2] for o in owed) or 'nothing'))
        if os.environ.get('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as f:
                f.write('owed=%s\n' % ('true' if owed else 'false'))
        return 0
    failed = 0
    for name, version, manifest in owed:
        work = tempfile.mkdtemp()
        try:
            publish_one(args[1], name, version, manifest, work)
        except (Exception, SystemExit) as e:
            failed = 1
            cu.report('%s %s is not published: %s' % (name, version, e))
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return failed


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
