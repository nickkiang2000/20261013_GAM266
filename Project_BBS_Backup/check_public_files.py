"""Read-only review of the explicit public source manifest and staged filenames."""
import argparse
import ipaddress
import json
from pathlib import Path
import re
import subprocess
import shutil
from pathlib import PurePosixPath

ROOT=Path(__file__).resolve().parent


PRIVATE_PARTS={'private','log','test-downloads','output','.presentation-build','backups','data','.venv','__pycache__'}


def public_name(name):
    path=PurePosixPath(name)
    return (bool(name) and not path.is_absolute() and '..' not in path.parts and '\\' not in name
            and not (set(path.parts)&PRIVATE_PARTS)
            and path.suffix.lower() not in {'.log','.tmp','.sqlite3','.sqlite','.db','.ans','.pptx','.ndjson'}
            and (path.suffix.lower()!='.json' or name.startswith('tests/fixtures/')))


def review_git(root,allowed,*,staged=False,tracked=False):
    problems=[]
    checks=[]
    if staged:checks.append(['diff','--cached','--name-only','--diff-filter=ACMR','-z'])
    if tracked:checks.append(['ls-files','--cached','-z'])
    for args in checks:
        result=subprocess.run(['git',*args],cwd=root,capture_output=True)
        if result.returncode:problems.append('Git review unavailable; inspect repository location.');continue
        for name in result.stdout.decode('utf-8',errors='replace').split('\0'):
            if name and (name not in allowed or not public_name(name)):
                problems.append('Not in public manifest: '+name)
    return sorted(set(problems))


def export_public_sources(root,target,allowed):
    root=Path(root).resolve();target=Path(target).resolve()
    if target==root or (target.exists() and (not target.is_dir() or any(target.iterdir()))):
        raise ValueError('Export destination must be a new or empty directory')
    sources=[]
    for name in sorted(allowed):
        source=(root/name).resolve()
        if not public_name(name) or not source.is_relative_to(root) or not source.is_file():
            raise ValueError('Invalid public source: '+name)
        sources.append((name,source))
    target.mkdir(parents=True,exist_ok=True)
    for name,source in sources:
        output=target/name;output.parent.mkdir(parents=True,exist_ok=True);shutil.copy2(source,output)
    return len(sources)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--staged',action='store_true',help='Also check Git staged paths; requires an existing repository.')
    parser.add_argument('--tracked',action='store_true',help='Also review every tracked path, including previously added private files.')
    parser.add_argument('--export',type=Path,metavar='DIRECTORY',help='Copy only reviewed public sources into a new or empty directory.')
    args=parser.parse_args()
    allowed={line.strip() for line in (ROOT/'public-files.txt').read_text(encoding='utf-8').splitlines() if line.strip() and not line.startswith('#')}
    problems=[]
    for name in sorted(allowed):
        if not public_name(name):
            problems.append(name+': private/generated data cannot be public');continue
        path=(ROOT/name).resolve()
        if not path.is_relative_to(ROOT) or not path.is_file():
            problems.append(name+': missing or outside project');continue
        text=path.read_text(encoding='utf-8')
        if re.search(r'[A-Za-z]:[/\\]Users[/\\][A-Za-z0-9_-]+',text):
            problems.append(name+': personal Windows home path')
        for match in re.findall(r'\b(?:\d{1,3}\.){3}\d{1,3}\b',text):
            try:ip=ipaddress.ip_address(match)
            except ValueError:continue
            if not ip.is_loopback and not any(ip in ipaddress.ip_network(net) for net in ('192.0.2.0/24','198.51.100.0/24','203.0.113.0/24')):
                problems.append(name+': review embedded IP address')
        if name.startswith('tests/fixtures/'):
            data=json.loads(text)
            if not all(row.get('synthetic') is True for row in data):problems.append(name+': non-synthetic fixture')
    problems.extend(review_git(ROOT,allowed,staged=args.staged,tracked=args.tracked))
    for message in problems:print(message)
    print(f'Reviewed {len(allowed)} public files. This is a limited automated check, not a Git history audit.')
    if args.export and not problems:
        try:
            count=export_public_sources(ROOT,args.export,allowed)
            print(f'Copied {count} public sources; private data was excluded.')
        except (OSError,ValueError) as exc:
            print('Export failed: '+str(exc));return True
    return bool(problems)


if __name__=='__main__':raise SystemExit(main())
