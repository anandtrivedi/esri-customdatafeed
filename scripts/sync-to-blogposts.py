#!/usr/bin/env python3
"""Copy this repo into databricks-solutions/databricks-blogposts as a pull-request branch.

This repo is the source of truth. The blogposts copy is one folder in a shared repo that changes only through
reviewed pull requests, so updates go one way: from here, with this script.

usage:
  python3 scripts/sync-to-blogposts.py --check       # run the checks only; write nothing
  python3 scripts/sync-to-blogposts.py               # commit the copy to branch sync/<folder> in the local clone
  python3 scripts/sync-to-blogposts.py --push --pr   # also push the branch to your fork and open or update the PR

Settings are in .blogpost-sync.json at the repo root. "replace_sections" swaps a "## " section of a copied Markdown
file for text that applies only to the blogposts copy (e.g. the SECURITY.md reporting contact). The copy comes from a git ref (default origin/main), so
only committed and pushed files are published. Each run rebuilds the branch from upstream/main plus one commit,
so the branch never drifts and you can run the script again whenever this repo changes.

One-time setup of the clone (the fork must exist under the account in "fork"):
  git clone git@github.com:<you>/databricks-blogposts.git ../databricks-blogposts
  git -C ../databricks-blogposts remote add upstream https://github.com/databricks-solutions/databricks-blogposts.git
"""
import argparse
import fnmatch
import io
import json
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CONFIG = REPO / '.blogpost-sync.json'
UPSTREAM = 'databricks-solutions/databricks-blogposts'
GUIDELINES = 'https://docs.google.com/document/d/1huddoy00RISUO6Xgsg_xdX89QzwmNzfIcpfBfMH-MtM/edit'
MAX_BYTES = 10 * 1024 * 1024
BINARY_EXT = {'.cdpk', '.jar', '.war', '.zip', '.whl', '.egg', '.tar', '.tgz', '.gz', '.exe', '.dll', '.so',
              '.dylib', '.pyc', '.class', '.parquet', '.db', '.sqlite'}
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg'}
# Workspace ids, internal links, company emails and cloud hostnames
SUSPECT = r'(?<![\d.])\d{16}\b|go/[a-z]|@databricks\.com|ec2-\d|\.cloud\.databricks\.(com|us)\b|azuredatabricks\.net|gcp\.databricks\.com|atlassian\.net|\.slack\.com|-\d{6,}[\w.-]*\.databricksapps\.(com|us)'
# Placeholders and public docs are fine
ALLOWED = r'(<[^>]+>|\{[^}]+\})[\w.-]*\.cloud\.databricks\.(com|us)|1234567890\d*|9007199254740881|example\.cloud|test\.cloud|docs\.databricks\.com|no-reply@databricks\.com|bugbounty@databricks\.com'


def run(*cmd, cwd=None, capture=True, check=True):
    r = subprocess.run(cmd, cwd=cwd, capture_output=capture, text=True)
    if check and r.returncode:
        sys.exit(f'failed: {" ".join(cmd)}\n{(r.stderr or r.stdout or "").strip()}')
    return r.stdout.strip() if capture else ''


def matches(path, patterns):
    for p in patterns:
        if p.endswith('/'):
            if path.startswith(p):
                return True
        elif path == p or fnmatch.fnmatchcase(path, p) or fnmatch.fnmatchcase(Path(path).name, p):
            return True
    return False


def select_files(ref, cfg):
    files = run('git', '-c', 'core.quotepath=off', 'ls-tree', '-r', '--name-only', ref, cwd=REPO).splitlines()
    return [f for f in files if matches(f, cfg['include']) and not matches(f, cfg.get('exclude', []))]


def check(ref, files, cfg):
    """Return (problems, suspects, images). Problems always stop the sync; suspects stop it unless allowed."""
    problems, suspects, images = [], [], []
    names = set(files)
    if 'LICENSE' not in names:
        problems.append('LICENSE is missing')
    elif 'Databricks License' not in run('git', 'show', f'{ref}:LICENSE', cwd=REPO)[:400]:
        problems.append('LICENSE is not the Databricks License')
    if 'README.md' not in names:
        problems.append('README.md is missing')
    elif f'github.com/{cfg["source_repo"]}' not in run('git', 'show', f'{ref}:README.md', cwd=REPO):
        problems.append(f'README.md does not link the project home, https://github.com/{cfg["source_repo"]}')

    suspect = re.compile('|'.join([SUSPECT] + cfg.get('block', [])), re.I)
    allowed = re.compile('|'.join([ALLOWED] + cfg.get('allow', [])), re.I)
    sizes = {}
    for line in run('git', '-c', 'core.quotepath=off', 'ls-tree', '-r', '-l', ref, cwd=REPO).splitlines():
        meta, path = line.split('\t', 1)
        sizes[path] = int(meta.split()[3]) if meta.split()[3].isdigit() else 0
    for f in files:
        ext = Path(f).suffix.lower()
        if ext in BINARY_EXT:
            problems.append(f'{f}: binary artifact ({ext}); publish source and build steps instead')
            continue
        if sizes.get(f, 0) > MAX_BYTES:
            problems.append(f'{f}: {sizes[f] / 1048576:.1f} MB is over the {MAX_BYTES // 1048576} MB limit')
        if ext in IMAGE_EXT and ext != '.svg':
            images.append(f)
            continue
        if matches(f, cfg.get('skip_scan', [])):
            continue
        try:
            text = subprocess.run(['git', 'show', f'{ref}:{f}'], cwd=REPO, capture_output=True, check=True).stdout.decode('utf-8')
        except (UnicodeDecodeError, subprocess.CalledProcessError):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            if suspect.search(allowed.sub('', line)):
                suspects.append(f'{f}:{i}: {line.strip()[:160]}')
    return problems, suspects, images


def replace_sections(target, cfg):
    """Swap whole "## " sections in the copied files: {"FILE.md": {"## Heading": "new body"}}. Missing ones stop the sync."""
    for name, sections in cfg.get('replace_sections', {}).items():
        path = target / name
        lines = path.read_text().splitlines(keepends=True)
        for heading, body in sections.items():
            starts = [i for i, l in enumerate(lines) if l.rstrip('\n') == heading]
            if len(starts) != 1:
                sys.exit(f'replace_sections: "{heading}" appears {len(starts)} times in {name}; expected once')
            start = starts[0]
            end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith('## ')), len(lines))
            lines[start:end] = [heading + '\n', '\n', body.rstrip('\n') + '\n', '\n']
        path.write_text(''.join(lines))


def gh_login():
    return run('gh', 'api', 'user', '--jq', '.login', check=False)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n\n')[0])
    ap.add_argument('--ref', default='origin/main', help='git ref to publish (default origin/main)')
    ap.add_argument('--check', action='store_true', help='run the checks only')
    ap.add_argument('--push', action='store_true', help='push the branch to your fork')
    ap.add_argument('--pr', action='store_true', help='open the pull request if none is open (implies --push)')
    ap.add_argument('--allow-suspects', action='store_true', help='sync even if lines look private (after a human look)')
    ap.add_argument('--trailer', action='append', default=[], help='extra commit message trailer, repeatable')
    ap.add_argument('--pr-footer', default='', help='last line of the pull request description')
    args = ap.parse_args()
    args.push = args.push or args.pr

    cfg = json.loads(CONFIG.read_text())
    folder, fork_owner = cfg['folder'], cfg['fork'].split('/')[0]
    if not re.fullmatch(r'\d{4}-\d{2}-[\w.-]+', folder):
        sys.exit(f'folder "{folder}" must follow YYYY-MM-<name>')
    if args.ref.startswith('origin/'):
        run('git', 'fetch', '-q', 'origin', cwd=REPO)
    sha = run('git', 'rev-parse', args.ref, cwd=REPO)

    files = select_files(args.ref, cfg)
    problems, suspects, images = check(args.ref, files, cfg)
    print(f'{cfg["source_repo"]}@{sha[:7]} ({args.ref}): {len(files)} files for {folder}/')
    for p in problems:
        print('  PROBLEM  ' + p)
    if suspects:
        print(f'\nLines that look private ({len(suspects)}):')
        for s in suspects:
            print('  ' + s)
    print(f'\nImages to check by eye ({len(images)}): ' + ', '.join(images))
    if problems or (suspects and not args.allow_suspects):
        sys.exit('\nNot synced. Fix the items above in this repo, commit, push, and run again.'
                 + ('' if problems else ' If the lines are fine, run again with --allow-suspects.'))
    if args.check:
        print('\nChecks passed (--check: nothing written).')
        return

    clone = (REPO / cfg.get('blogposts_clone', '../databricks-blogposts')).resolve()
    if not (clone / '.git').exists():
        sys.exit(f'No clone at {clone}. See the one-time setup in this script\'s docstring.')
    if UPSTREAM not in run('git', 'remote', 'get-url', 'upstream', cwd=clone, check=False):
        sys.exit(f'{clone}: remote "upstream" must point to {UPSTREAM}')
    if run('git', 'status', '--porcelain', cwd=clone):
        sys.exit(f'{clone} has uncommitted changes; commit or stash them first')

    branch = cfg.get('branch') or f'sync/{folder}'  # "branch" keeps an open PR's branch after a rename
    run('git', 'fetch', '-q', 'upstream', 'main', cwd=clone)
    run('git', 'checkout', '-q', '-B', branch, 'upstream/main', cwd=clone)
    target = clone / folder
    shutil.rmtree(target, ignore_errors=True)
    archive = subprocess.run(['git', 'archive', '--format=tar', args.ref, '--', *files], cwd=REPO,
                             capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(target, filter='data')
    replace_sections(target, cfg)

    owners = ' '.join(cfg['codeowners'])
    codeowners = clone / 'CODEOWNERS'
    text = codeowners.read_text()
    if not re.search(rf'^/{re.escape(folder)}/?\*?\s', text, re.M):
        codeowners.write_text(text.rstrip('\n') + f'\n/{folder}/* {owners}\n')

    run('git', 'add', '-A', '--', folder, 'CODEOWNERS', cwd=clone)
    if subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=clone).returncode == 0:
        print(f'\n{folder}/ on upstream/main already matches {sha[:7]}; nothing to commit.')
        return
    existed = run('git', 'ls-tree', '--name-only', 'upstream/main', '--', folder, cwd=clone)
    subject = f'{"Update" if existed else "Add"} {folder} from {cfg["source_repo"]}@{sha[:7]}'
    body = f'Copied by scripts/sync-to-blogposts.py from https://github.com/{cfg["source_repo"]}/tree/{sha}'
    msg = '\n\n'.join([subject, body] + (['\n'.join(args.trailer)] if args.trailer else []))
    run('git', 'commit', '-q', '-m', msg, cwd=clone)
    stat = run('git', 'diff', '--shortstat', 'upstream/main', 'HEAD', cwd=clone)
    print(f'\nCommitted on {branch} in {clone}: {stat}')

    if not args.push:
        print(f'Review it with: git -C {clone} show --stat\nThen run again with --push --pr.')
        return
    login = gh_login()
    if args.pr and login != fork_owner:
        sys.exit(f'gh is signed in as "{login}"; run: gh auth switch -u {fork_owner}')
    run('git', 'push', '-q', '--force', 'origin', branch, cwd=clone, capture=False)
    print(f'Pushed {branch} to {cfg["fork"]}.')
    if not args.pr:
        return

    open_prs = json.loads(run('gh', 'pr', 'list', '-R', UPSTREAM, '--head', branch, '--state', 'open',
                              '--json', 'url,headRepositoryOwner'))
    mine = [p['url'] for p in open_prs if p['headRepositoryOwner']['login'] == fork_owner]
    if mine:
        print(f'Updated the open pull request: {mine[0]}')
        return
    blog = cfg.get('blog_url') or 'The link will be added to the README once the post is published.'
    pr_body = '\n\n'.join(filter(None, [
        f'Adds the companion code for the blog post **{cfg["pr_title"]}** under a new `{folder}/` folder.',
        cfg.get('pr_summary', ''),
        f'- `{folder}/`: a copy of https://github.com/{cfg["source_repo"]} at `{sha[:7]}`, the project home where '
        f'the code is maintained. The README links back to it.\n- `CODEOWNERS`: adds {owners} as owner of the new folder.',
        f'I have read the guidelines in [How do I get my blog code published?]({GUIDELINES}). No sensitive '
        f'information, no PII and no external datasets. The README lists the licenses of the third-party packages used.',
        f'Blog post: {blog}',
        args.pr_footer,
    ]))
    url = run('gh', 'pr', 'create', '-R', UPSTREAM, '--base', 'main', '--head', f'{fork_owner}:{branch}',
              '--title', cfg['pr_title'], '--body', pr_body)
    print(f'Opened {url}')


if __name__ == '__main__':
    main()
