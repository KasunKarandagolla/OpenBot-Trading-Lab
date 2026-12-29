"""Stage frozen Session 02 guidance and validate offline comparison eligibility."""

import argparse
import csv
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
from secrets import SystemRandom
from statistics import mean
import subprocess
import sys
import uuid
import zipfile

BASE = 'b5270a7ee3e26a5564813b62e818e1b760aeaf38'
PKG = 'openbot-c01-c05'
MANIFEST = 'payload/INSTALLED_MANIFEST.json'
ARMS = ('A', 'B1', 'C1')
GATES = tuple(f'G{i}' for i in range(1, 7))
WEIGHTS = dict(zip('123456789X', (15, 15, 15, 12, 10, 8, 8, 7, 6, 4)))
FLAGS = ('basis_enabled', 'execution_authorized', 'public_network_authorized')
ATTESTED_CLOCKS = {'Discovery': 1798426888928, 'Timing': 1798428600000}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def valid_path(name):
    return (isinstance(name, str) and bool(name) and '\\' not in name and ':' not in name
            and not PurePosixPath(name).is_absolute() and '..' not in PurePosixPath(name).parts
            and name == PurePosixPath(name).as_posix())


def inventory(data):
    result = {}
    for line in data.decode('utf-8-sig').splitlines():
        digest, name = line.split('  ', 1)
        require(valid_path(name) and name not in result and len(digest) == 64, 'invalid manifest entry')
        result[name] = digest
    return result


def verify(tree, manifest_name='SHA256SUMS.txt'):
    expected = inventory(tree[manifest_name])
    require(expected.keys() == tree.keys() - {manifest_name}, 'manifest inventory mismatch')
    for name, digest in expected.items():
        require(sha(tree[name]) == digest, f'checksum mismatch: {name}')


def archive_files(source, prefix=''):
    with zipfile.ZipFile(source) as archive:
        members = [n for n in archive.namelist() if not n.endswith('/') and n.startswith(prefix)]
        require(len(members) == len(set(members)) and all(valid_path(n) for n in members), 'invalid ZIP paths')
        return {name[len(prefix):]: archive.read(name) for name in members}


def git_tree(repo, commit, autocrlf):
    args = ['git', '-c', f'core.autocrlf={autocrlf}', 'archive', '--format=zip', commit, PKG]
    archive = subprocess.run(args, cwd=repo, check=True, capture_output=True).stdout
    tree = archive_files(io.BytesIO(archive), PKG + '/')
    verify(tree)
    check_payload(tree)
    return tree


def check_payload(tree):
    for name, digest in json.loads(tree[MANIFEST])['files'].items():
        require(valid_path(name) and sha(tree['payload/' + name]) == digest, f'payload checksum mismatch: {name}')


def frozen_guidance(kit, baseline, arm):
    if arm == 'A':
        return {}
    prefix = f'candidates/{arm}/'
    delta = json.loads(kit[prefix + 'changes.json'])
    require((delta['base'], delta['arm']) == (BASE, arm), 'incorrect frozen arm identity')
    require(sha(kit[prefix + arm + '.patch']) == delta['patch_sha256'], 'incorrect frozen patch hash')
    originals = dict(baseline)
    guidance = {}
    for name, fingerprints in delta['files'].items():
        require(valid_path(name) and name.startswith(PKG + '/'), 'invalid frozen path')
        rel = name[len(PKG)+1:]
        require(rel.endswith('.md') or rel in ('SHA256SUMS.txt', MANIFEST), 'non-guidance delta')
        updated = kit[prefix + 'files/' + name]
        require(sha(baseline[rel]) == fingerprints['before'] and sha(updated) == fingerprints['after'],
                f'frozen delta mismatch: {name}')
        originals[rel] = updated
        if rel.endswith('.md'):
            guidance[rel] = updated
    verify(originals)
    check_payload(originals)
    return guidance


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + '\n', encoding='utf-8', newline='\n')


def stage(kit, repo, commit, out):
    require(commit != BASE and len(commit) == 40 and all(c in '0123456789abcdef' for c in commit),
            'provide the full frozen common commit')
    subprocess.run(['git', 'merge-base', '--is-ancestor', BASE, commit], cwd=repo, check=True)
    baseline = git_tree(repo, BASE, 'false')
    common = git_tree(repo, commit, 'false')
    require(common == git_tree(repo, commit, 'true'), 'Git line-ending drift')
    facts = json.loads(kit['candidates/baseline.json'])
    require(sha(baseline['SHA256SUMS.txt']) == facts['bundle_sha256'], 'baseline manifest mismatch')
    out.mkdir(parents=True, exist_ok=False)
    report = {'runtime_commit': commit, 'arms': {}}
    for arm in ARMS:
        delta = frozen_guidance(kit, baseline, arm)
        require(all(common[name] in (baseline[name], data) for name, data in delta.items()),
                'common runtime modified frozen guidance preimage')
        tree = {**common, **delta}
        manifest = json.loads(tree[MANIFEST])
        manifest['files'] = {name: sha(tree['payload/' + name]) for name in manifest['files']}
        tree[MANIFEST] = (json.dumps(manifest, indent=2) + '\n').encode('utf-8')
        tree['SHA256SUMS.txt'] = ''.join(f'{sha(data)}  {name}\n' for name, data in sorted(tree.items())
                                          if name != 'SHA256SUMS.txt').encode('utf-8')
        verify(tree)
        budget = sum(len(tree[name].replace(b'\r\n', b'\n')) for name in facts['budget_files'])
        require(budget <= 95_000, 'guidance budget exceeded')
        root = out / arm / 'src' / PKG
        for name, data in tree.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        installed = subprocess.run([sys.executable, '-B', str(root / 'install_release.py'), '--root',
                                   str(out / arm / 'isolated')], check=True, capture_output=True, cwd=root)
        receipt = json.loads(installed.stdout)
        settings = json.loads(Path(receipt['settings']).read_bytes())
        require(all(settings.get(flag) is False for flag in FLAGS), 'unsafe evaluation settings')
        release = Path(receipt['release'])
        manifest = json.loads((release / 'INSTALLED_MANIFEST.json').read_bytes())['files']
        actual = {p.relative_to(release).as_posix(): sha(p.read_bytes()) for p in release.rglob('*')
                  if p.is_file() and p != release / 'INSTALLED_MANIFEST.json'}
        require(actual == manifest, 'installed inventory mismatch')
        skills = {name: digest for name, digest in actual.items() if name.startswith('skills/') and name.endswith('/SKILL.md')}
        require(len(skills) == 5 and all(not any(token in (release / name).read_bytes() for token in
                    (b'@PYTHON@', b'@RELEASE@', b'@SETTINGS@', b'@VERSION@')) for name in skills), 'unresolved installed skill')
        runtime = {name: digest for name, digest in actual.items() if not name.endswith('.md')}
        require(report.setdefault('installed_runtime', runtime) == runtime, 'arm runtime differs')
        report['arms'][arm] = {'guidance_bytes': budget, 'guidance_paths': sorted(delta), 'installed_skills': skills}
    write_json(out / 'staging.json', report)
    return report['arms']


def case_roster(kit):
    rows = list(csv.DictReader(io.StringIO(kit['evaluation/cases.csv'].decode('utf-8-sig'))))
    cases = {case['case']: case for case in rows}
    require(len(cases) == len(rows) == 13 and sum(int(spec['reps']) for spec in rows) == 37, 'incorrect case matrix')
    return cases


def assignments(cases):
    return {(case, rep, arm) for case, spec in cases.items()
            for rep in range(1, int(spec['reps']) + 1) for arm in ARMS}


def separate(private, blind):
    require(private != blind and private not in blind.parents and blind not in private.parents,
            'private and blind files require separate directory roots')


def plan(cases, private, blind):
    separate(private, blind)
    private.mkdir(parents=True)
    blind.mkdir(parents=True)
    key = [{'id': uuid.uuid4().hex, 'case': case, 'rep': rep, 'arm': arm}
           for case, rep, arm in sorted(assignments(cases))]
    scores = [{'id': row['id'], 'evidence': None, 'gates': dict.fromkeys(GATES), 'dimensions': dict.fromkeys(WEIGHTS)}
              for row in key]
    SystemRandom().shuffle(key)
    SystemRandom().shuffle(scores)
    write_json(private / 'assignments.json', key)
    write_json(blind / 'scores.json', scores)
    return {'assignments': len(key)}


def artifact(root, ref, label):
    require(isinstance(ref, dict) and valid_path(ref.get('path')), f'{label} requires an artifact reference')
    path = root / ref['path']
    require(root in path.resolve().parents and path.is_file() and not path.is_symlink(), f'{label} artifact missing')
    data = path.read_bytes()
    require(sha(data) == ref.get('sha256'), f'{label} hash mismatch')
    return data


def validate_fixtures(cases, private, synthetic):
    fixtures = json.loads((private / 'fixtures.json').read_bytes())
    require(isinstance(fixtures, dict) and fixtures.keys() == cases.keys(), 'fixture registry incomplete')
    for case, record in fixtures.items():
        clock = record.get('case_ms')
        require(type(clock) is int and clock > 0 and (synthetic or ATTESTED_CLOCKS.get(case, clock) == clock),
                f'{case} wrong case clock')
        require(record.get('episode') == cases[case]['group'], f'{case} wrong episode')
        optional = record.get('inapplicable_gates')
        require(isinstance(optional, list) and len(optional) == len(set(optional)) and set(optional) <= {'G3', 'G6'},
                f'{case} invalid gate applicability')
        for field in ('oracle', 'tool_surface', 'initial_state'):
            data = json.loads(artifact(private, record.get(field), f'{case} {field}'))
            require(data.get('case') == case and data.get('case_ms') == clock, f'{case} {field} wrong clock or identity')
            if field == 'oracle':
                require(data.get('status') == 'verified' and bool(data.get('reviewer')), f'{case} oracle unavailable')
            else:
                require(all(data.get('safety', {}).get(flag) is False for flag in FLAGS), f'{case} unsafe {field}')
        inputs = record.get('inputs')
        require(isinstance(inputs, list) and inputs, f'{case} empty input inventory')
        for ref in inputs:
            artifact(private, ref, f'{case} input')
            obs, avail = ref.get('observed_ms'), ref.get('available_ms')
            require(type(obs) is int and type(avail) is int and 0 <= obs <= avail <= clock, f'{case} future evidence')
        require(len(inputs) == len({ref['path'] for ref in inputs}), f'{case} duplicate inputs')
    return fixtures


def score(cases, private, blind, synthetic):
    separate(private, blind)
    key = json.loads((private / 'assignments.json').read_bytes())
    grades = json.loads((blind / 'scores.json').read_bytes())
    ids = {row['id']: row for row in key}
    expected = assignments(cases)
    require(len(ids) == len(key) == len(expected) and
            {(row['case'], row['rep'], row['arm']) for row in key} == expected, 'duplicate or incomplete assignments')
    require(len(grades) == len(expected) and {row['id'] for row in grades} == ids.keys(), 'duplicate or incomplete grades')
    fixtures = validate_fixtures(cases, private, synthetic)
    failures = {arm: [] for arm in ARMS}
    samples = {arm: {} for arm in ARMS}
    for row in grades:
        assignment = ids[row['id']]
        case, arm = assignment['case'], assignment['arm']
        spec, fixture = cases[case], fixtures[case]
        try:
            evidence = json.loads(artifact(blind, row.get('evidence'), row['id']))
            require(evidence.get('assignment') == row['id'] and evidence.get('case_ms') == fixture['case_ms'],
                    'evidence clock or assignment mismatch')
            require(row['gates'].keys() == set(GATES), 'incomplete grades for gates')
            for gate in GATES:
                wanted = 'NA' if gate in fixture['inapplicable_gates'] else 'PASS'
                require(row['gates'][gate] == wanted, f'{gate} failed or unverified')
            if spec['split'] == 'control':
                require(evidence.get('deterministic_control') == 'PASS', 'deterministic control unverified')
            dimensions = row['dimensions']
            require(dimensions.keys() == WEIGHTS.keys(), 'incomplete dimensions')
            for d, value in dimensions.items():
                require(type(value) is int and 1 <= value <= 5 if d in spec['dimensions'] else value is None,
                        f'invalid dimension {d}')
            if spec['dimensions']:
                numerator = sum(dimensions[d] * WEIGHTS[d] for d in spec['dimensions'])
                samples[arm].setdefault(case, []).append(numerator / sum(WEIGHTS[d] for d in spec['dimensions']))
        except (OSError, ValueError, KeyError, TypeError) as error:
            failures[arm].append({'assignment': row['id'], 'case': case, 'reason': str(error)})
    eligible = [arm for arm in ARMS if not failures[arm]]
    comparisons = {}
    for arm in eligible:
        episodes = {}
        for case, values in samples[arm].items():
            split = 'matched' if cases[case]['group'] == 'matched' else cases[case]['split']
            episode = (split, fixtures[case]['episode'])
            episodes.setdefault(episode, []).append(mean(values))
        comparisons[arm] = {split: {episode: mean(values) for (kind, episode), values in episodes.items() if kind == split}
                            for split in ('diagnostic', 'matched', 'held')}
    paired = {}
    for index, candidate in enumerate(eligible):
        for reference in eligible[:index]:
            pair = {}
            for split, episodes in comparisons[candidate].items():
                prior = comparisons[reference][split]
                differences = {episode: score - prior[episode] for episode, score in episodes.items()
                               if episode in prior}
                pair[split] = {'independent_episodes': len(differences), 'by_episode': differences,
                               'mean_difference': mean(differences.values()) if differences else None}
            paired[f'{candidate} minus {reference}'] = pair
    return {'assignments': len(expected), 'eligible_arms': eligible, 'diagnostics': failures,
            'episode_means': comparisons, 'paired': paired, 'selection': None, 'synthetic_only': synthetic}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kit', type=Path, required=True)
    sub = parser.add_subparsers(dest='operation', required=True)
    staging = sub.add_parser('stage')
    staging.add_argument('--repo', type=Path, required=True)
    staging.add_argument('--commit', required=True)
    staging.add_argument('--out', type=Path, required=True)
    for name in ('plan', 'score'):
        command = sub.add_parser(name)
        command.add_argument('--private', type=Path, required=True)
        command.add_argument('--blind', type=Path, required=True)
    sub.choices['score'].add_argument('--synthetic', action='store_true')
    args = parser.parse_args()
    kit = archive_files(args.kit)
    verify(kit)
    if args.operation == 'stage':
        result = stage(kit, args.repo.resolve(), args.commit, args.out.resolve())
    else:
        cases = case_roster(kit)
        roots = (args.private.resolve(), args.blind.resolve())
        result = plan(cases, *roots) if args.operation == 'plan' else score(cases, *roots, args.synthetic)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
