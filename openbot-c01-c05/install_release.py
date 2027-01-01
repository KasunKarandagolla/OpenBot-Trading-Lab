"""Install immutable release files and generate a path-bound OpenBot skill. No network or OpenBot registry changes."""
import argparse, hashlib, json, os, re, shutil, sys, tempfile
from pathlib import Path

VERSION='1.4.0-rc7-dev14-c2.2-g2-r1'
HERE=Path(__file__).resolve().parent
WIN_PATH_BUDGET=240

def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()

def _win_long_paths_enabled():
    if os.name!='nt':return True
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,r'SYSTEM\CurrentControlSet\Control\FileSystem') as k:
            val,_=winreg.QueryValueEx(k,'LongPathsEnabled')
            return bool(val)
    except Exception:
        return False

def _check_path_budget(release:Path,rel_paths):
    if os.name!='nt' or _win_long_paths_enabled():return
    worst_len=0;worst_path=''
    for rel in rel_paths:
        cand=str(release/rel)
        if len(cand)>worst_len:worst_len=len(cand);worst_path=cand
    if worst_len>WIN_PATH_BUDGET:
        raise ValueError(f'Target Windows path exceeds safe {WIN_PATH_BUDGET}-char budget ({worst_len} chars: {worst_path}); choose a shorter --root or enable Windows LongPathsEnabled.')

def _render_c05_launcher(python_exe:Path)->bytes:
    py_win=str(python_exe)
    lines=[
        '@echo off',
        'setlocal',
        'set "PYTHONUTF8=1"',
        f'set "OPENBOT_PYTHON={py_win}"',
        'REM Single-instance PID/lockfile guard is enforced inside c05_worker.py (`run` command).',
        'REM Exit codes: 0 = clean stop, exit code 10 = duplicate worker blocked (do NOT restart-loop), other = recoverable crash.',
        'REM Tiered Binance WebSocket streaming is ON by default whenever --enable-public-network is passed (pass --disable-ws to opt out).',
        'REM Prefer per-user Windows Scheduled Task supervision via register_c05_windows_task.ps1 so the worker survives OpenBot reloads and turn exits.',
        'REM Logs rotate next to the C05 DB in logs\\c05_worker.log with immediate flush and secret redaction.',
        'if not exist "%OPENBOT_PYTHON%" (',
        '  echo [ERROR] Bound Python interpreter not found: "%OPENBOT_PYTHON%" 1>&2',
        '  exit /b 9009',
        ')',
        '"%OPENBOT_PYTHON%" "%~dp0c05_worker.py" %*',
        'exit /b %ERRORLEVEL%',
        '',
    ]
    return '\r\n'.join(lines).encode('utf-8')

_TRANSIENT_DIR_PARTS = frozenset(('__pycache__', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.git'))
_TRANSIENT_FILE_NAMES = frozenset(('SHA256SUMS.txt', '.DS_Store', 'Thumbs.db'))


def _is_package_release_file(rel_path: Path) -> bool:
    if any(part in _TRANSIENT_DIR_PARTS for part in rel_path.parts):
        return False
    if rel_path.suffix == '.pyc' or rel_path.name in _TRANSIENT_FILE_NAMES:
        return False
    return True


def verify_bundle():
    listed=set()
    for line in (HERE/'SHA256SUMS.txt').read_text(encoding='utf-8').splitlines():
        h,rel=line.split('  ',1);raw=HERE/rel;p=raw.resolve()
        if rel in listed or HERE not in p.parents or raw.is_symlink() or not p.is_file() or sha(p)!=h:raise ValueError('Bundle mismatch: '+rel)
        listed.add(rel)
    actual={x.relative_to(HERE).as_posix() for x in HERE.rglob('*') if x.is_file() and _is_package_release_file(x.relative_to(HERE))}
    # Historical checksum files in protected baseline are included in manifest.
    actual.update(x.relative_to(HERE).as_posix() for x in HERE.rglob('SHA256SUMS.txt') if x!=HERE/'SHA256SUMS.txt' and not any(part in _TRANSIENT_DIR_PARTS for part in x.relative_to(HERE).parts))
    if listed!=actual:raise ValueError('Unlisted or missing package files: '+str(sorted(actual^listed)[:10]))

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--root',required=True);p.add_argument('--authorize-public-network',action='store_true',help='For NEW settings only: authorize user-invoked bounded public read-only market research; no calls during install');p.add_argument('--previous-settings',help='Exact currently active settings path; required for upgrade of an existing owner root');p.add_argument('--collector-v4-path',help='Optional local read-only Collector V4 SQLite path (collector_v4.sqlite3)')
    p.add_argument('--source-commit', help='Verified full Git commit of the installation package')
    a=p.parse_args()
    if a.source_commit and not re.fullmatch(r'[0-9a-f]{40}', a.source_commit):
        p.error('--source-commit must be a full lowercase Git commit')
    if sys.version_info<(3,10):raise SystemExit('Python 3.10+ required')
    verify_bundle()
    root=Path(a.root).expanduser().resolve();release=root/'releases'/VERSION;settings=root/f'settings.{VERSION}.json'
    prior_names=list(root.glob('settings*.json')) if root.exists() else []
    if prior_names and not a.previous_settings and not settings.exists():
        raise ValueError('Explicit --previous-settings required for existing owner root')
    previous=None
    if a.previous_settings:
        old=Path(a.previous_settings).expanduser().resolve()
        if not old.is_file():raise ValueError('Previous settings not found')
        previous=json.loads(old.read_text(encoding='utf-8-sig'))
        if previous.get('schema')!='openbot-research-settings-v1':raise ValueError('Previous settings schema mismatch')
    root.mkdir(parents=True,exist_ok=True);release.parent.mkdir(exist_ok=True)
    py_exe=Path(sys.executable).resolve()
    py_posix=py_exe.as_posix()
    template=(HERE/'SKILL.template.md').read_text(encoding='utf-8')
    skill=template.replace('@PYTHON@',py_posix).replace('@RELEASE@',release.as_posix()).replace('@SETTINGS@',settings.as_posix()).replace('@VERSION@',VERSION)
    with tempfile.TemporaryDirectory(prefix='install-',dir=release.parent) as d:
        st=Path(d)/'new';st.mkdir()
        for part in ('runtime','c01','tools'):shutil.copytree(HERE/'payload'/part,st/part,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
        # Bind exact Python interpreter path into installed c05_monitor.cmd launcher (S1-09).
        (st/'runtime'/'c05_monitor.cmd').write_bytes(_render_c05_launcher(py_exe))
        shutil.copyfile(HERE/'payload'/'requirements.txt',st/'requirements.txt')
        dest=st/'skills'/'openbot-integrated-market-research'/'SKILL.md';dest.parent.mkdir(parents=True);dest.write_text(skill,encoding='utf-8')
        vis_src=HERE/'payload'/'skills'/'openbot-visual-structure-analyst'/'SKILL.md'
        if vis_src.is_file():
            vdest=st/'skills'/'openbot-visual-structure-analyst'/'SKILL.md';vdest.parent.mkdir(parents=True)
            marker='Collector V4 & Selective Visualization Note (1.4.0-rc7-dev14-c2.1):'
            vdest.write_text(vis_src.read_text(encoding='utf-8').replace(
                marker, f'Collector V4 & Selective Visualization Note ({VERSION}):'), encoding='utf-8', newline='\n')
        c04_tpl=HERE/'C04_SKILL.template.md'
        c04_src=HERE/'payload'/'skills'/'openbot-opportunity-research'/'SKILL.md'
        if c04_tpl.is_file():
            c04_skill=c04_tpl.read_text(encoding='utf-8').replace('@PYTHON@',py_posix).replace('@RELEASE@',release.as_posix()).replace('@VERSION@',VERSION)
            c04_dest=st/'skills'/'openbot-opportunity-research'/'SKILL.md';c04_dest.parent.mkdir(parents=True);c04_dest.write_text(c04_skill,encoding='utf-8')
        elif c04_src.is_file():
            c04_dest=st/'skills'/'openbot-opportunity-research'/'SKILL.md';c04_dest.parent.mkdir(parents=True);shutil.copyfile(c04_src,c04_dest)
        for name in ('openbot-strategy-compilation',):
            dst=st/'skills'/name/'SKILL.md';dst.parent.mkdir(parents=True)
            src=(HERE/'payload'/'skills'/name/'SKILL.md').read_text(encoding='utf-8').replace('@VERSION@',VERSION)
            src = src.replace('Architecture D, Release 1.4.0-rc7-dev8', 'Architecture D, Release '+VERSION)
            dst.write_text(src+'\nBound release: '+release.as_posix()+'\nPython: '+py_posix+'\nSettings: '+settings.as_posix()+'\nReal-money execution: hard-locked disabled (`execution_authorized=false`).\n',encoding='utf-8')
        dst=st/'skills'/'openbot-c01-c04-orchestration'/'SKILL.md';dst.parent.mkdir(parents=True)
        dst.write_text((HERE/'ORCHESTRATION_SKILL.template.md').read_text(encoding='utf-8').replace('@PYTHON@',py_posix).replace('@RELEASE@',release.as_posix()).replace('@SETTINGS@',settings.as_posix()).replace('@VERSION@',VERSION),encoding='utf-8')
        rel_files=[f.relative_to(st).as_posix() for f in sorted(st.rglob('*')) if f.is_file()]
        _check_path_budget(release,rel_files+['INSTALLED_MANIFEST.json'])
        paths={rel:sha(st/rel) for rel in rel_files}
        installed = {'version': VERSION, 'source_commit': a.source_commit, 'files': paths}
        (st/'INSTALLED_MANIFEST.json').write_text(json.dumps(installed,indent=2)+'\n',encoding='utf-8')
        if release.exists():
            current=json.loads((release/'INSTALLED_MANIFEST.json').read_text(encoding='utf-8'))
            if current!=installed or any(not (release/k).is_file() or sha(release/k)!=v for k,v in paths.items()):raise ValueError('Existing release differs; preserve it and choose a new root. No overwrite.')
        else:st.rename(release)
    if not settings.exists():
        s=json.loads((HERE/'settings.example.json').read_text(encoding='utf-8'))
        if previous is not None:
            # Preserve all prior owner settings, including unknown owner-specific keys.
            s={**s,**previous}
            s['state_dir']=previous.get('state_dir') or str(root/'state')
        else:
            s['runs_dir']=str(root/'runs');s['state_dir']=str(root/'state')
        if a.collector_v4_path:
            s['collector_v4_path']=str(Path(a.collector_v4_path).expanduser().resolve())
        s['basis_private_root']=s.get('basis_private_root') or str(Path(s['runs_dir']).parent/'basis_private')
        s['public_network_authorized']=bool(a.authorize_public_network or (previous is not None and previous.get('public_network_authorized') is True))
        s['use_market_cache_v2']=True
        s['collector_enabled']=True if previous is None else bool(previous.get('collector_enabled',True))
        s['c05_shadow_enabled']=True
        s['c05_live_enabled']=True
        s['execution_authorized']=False
        s['production_routable']=False
        # Basis is permanently retired; never carry over active Basis flags.
        s['basis_enabled']=False;s['basis_routine_breadth']=False
        s['c01_c02_v131_enabled']=True
        with settings.open('x',encoding='utf-8') as f:json.dump(s,f,indent=2);f.write('\n')
    else:
        s=json.loads(settings.read_text(encoding='utf-8-sig'))
        if s.get('schema')!='openbot-research-settings-v1':raise ValueError('Existing settings schema mismatch; left unchanged')
    if s.get('execution_authorized') is not False:raise ValueError('Real-money execution must remain strictly disabled (execution_authorized=false)')
    if s.get('c01_c02_v131_enabled') is not True:raise ValueError('v1.4.0 settings require explicit c01_c02_v131_enabled=true; existing settings left unchanged')
    print(json.dumps({'status':'files_installed_not_registered','version':VERSION,'source_commit':a.source_commit,'release':str(release),'settings':str(settings),'skill':str(release/'skills'/'openbot-integrated-market-research'/'SKILL.md'),'c04_skill':str(release/'skills'/'openbot-opportunity-research'/'SKILL.md') if (release/'skills'/'openbot-opportunity-research'/'SKILL.md').is_file() else None,'c05_skill':str(release/'skills'/'openbot-strategy-compilation'/'SKILL.md'),'orchestration_skill':str(release/'skills'/'openbot-c01-c04-orchestration'/'SKILL.md'),'c05_launcher':str(release/'runtime'/'c05_monitor.cmd'),'c05_windows_task_script':str(release/'runtime'/'register_c05_windows_task.ps1'),'python':str(py_exe),'public_network_authorized':s.get('public_network_authorized'),'use_market_cache_v2':s.get('use_market_cache_v2'),'collector_v4_path':s.get('collector_v4_path'),'c05_shadow_enabled':s.get('c05_shadow_enabled'),'execution_authorized':s.get('execution_authorized'),'runs_dir':s.get('runs_dir'),'next':'Register the generated skills in OpenBot for Jackal, install requirements.txt, configure the webhook signing secret for Jackal C05 Shared Host Wakeup, and register/start the Architecture D worker via register_c05_windows_task.ps1 -Apply (or c05_monitor.cmd run). No OpenBot registry changes or network calls made.'},indent=2))
if __name__=='__main__':main()
