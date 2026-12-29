"""Stage frozen Session 02 guidance and validate offline comparison eligibility."""

import argparse
import csv
import hashlib
import io
import json
import re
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
ORIGINAL_ANCHORS = {'Discovery': 1798426888928, 'Timing': 1798428600000}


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


def _pinned_json(path, digest, label):
    require(path is not None and isinstance(digest, str) and re.fullmatch(r'[a-f0-9]{64}', digest),
            f'{label} requires an independently supplied SHA-256 pin')
    data = path.read_bytes()
    require(sha(data) == digest, f'{label} hash mismatch')
    return json.loads(data)


def _dispatch_stages(case, spec):
    # Preserve the original roster ranges and the two independent LIT witness clocks.
    labels = set()
    for first, end in re.findall(r'C0([1-5])(?:-C0([1-5]))?', spec['stages']):
        labels.update(f'C0{index}' for index in range(int(first), int(end or first) + 1))
    if 'orchestration' in spec['stages']:
        labels.add('orchestration')
    if case == 'Ordering':
        labels.remove('C05')
        labels.update(('C05_before_second_close', 'C05_after_second_close'))
    return labels


def _clock_proof(private, ref, case, stage, clock):
    proof = json.loads(artifact(private, ref, f'{case} {stage} clock proof'))
    require(isinstance(proof, dict) and (proof.get('case'), proof.get('stage'), proof.get('clock_ms')) == (case, stage, clock),
            f'{case} {stage} clock proof identity mismatch')
    require(proof.get('basis') in ('original_acquisition', 'original_receipt', 'qualified_reconstruction')
            and isinstance(proof.get('reviewer'), str) and proof['reviewer'].strip(),
            f'{case} {stage} lacks independently reviewed clock provenance')
    require(proof.get('basis') != 'qualified_reconstruction' or bool(proof.get('limitations')),
            f'{case} {stage} reconstruction limitations required')
    source = json.loads(artifact(private, proof.get('source'), f'{case} {stage} original clock source'))
    key = proof.get('clock_field')
    require(isinstance(source, dict) and isinstance(key, str) and type(source.get(key)) is int
            and source[key] == clock, f'{case} {stage} source does not support the clock')


def _real_case_pin(private, case, spec, record, pinned):
    require(pinned.get('fixture') == record, f'{case} fixture differs from independently pinned inventory')
    require((record.get('split'), record.get('episode')) == (spec['split'], spec['group']), f'{case} wrong split or episode')
    clock = record['case_ms']
    _clock_proof(private, pinned.get('case_proof'), case, 'case', clock)
    if case in ORIGINAL_ANCHORS and clock != ORIGINAL_ANCHORS[case]:
        approval = json.loads(artifact(private, pinned.get('anchor_revision'), f'{case} anchor revision'))
        require((approval.get('case'), approval.get('original_ms'), approval.get('approved_ms'))
                == (case, ORIGINAL_ANCHORS[case], clock)
                and approval.get('outcome_blind') is True and bool(approval.get('reviewer'))
                and bool(approval.get('reason')), f'{case} revised clock lacks independent approval')
    stages = pinned.get('dispatch')
    require(isinstance(stages, dict) and stages.keys() == _dispatch_stages(case, spec),
            f'{case} missing or unexpected dispatch clocks')
    for stage, node in stages.items():
        require(isinstance(node, dict) and type(node.get('clock_ms')) is int and node['clock_ms'] >= clock,
                f'{case} {stage} invalid dispatch clock')
        _clock_proof(private, node.get('proof'), case, stage, node['clock_ms'])
    ordered = [stages[key]['clock_ms'] for key in sorted(stages) if re.fullmatch(r'C0[1-5]', key)]
    require(ordered == sorted(ordered), f'{case} dispatch clocks out of order')
    if case == 'Ordering':
        require(stages['C05_before_second_close']['clock_ms'] < stages['C05_after_second_close']['clock_ms'],
                'Ordering requires distinct ordered dispatches')
    return stages


def validate_fixtures(cases, private, synthetic, *, clocks_path=None, clocks_sha256=None):
    pinned_cases = None
    if not synthetic:
        pins = _pinned_json(clocks_path, clocks_sha256, 'real case clocks')
        require(pins.get('schema') == 'jackal-session02-clock-attestation-v1', 'invalid clock manifest schema')
        pinned_cases = pins.get('cases')
        require(isinstance(pinned_cases, dict) and pinned_cases.keys() == cases.keys(), 'unpinned real case clocks')
    fixtures = json.loads((private / 'fixtures.json').read_bytes())
    require(isinstance(fixtures, dict) and fixtures.keys() == cases.keys(), 'fixture registry incomplete')
    for case, record in fixtures.items():
        clock = record.get('case_ms')
        require(type(clock) is int and clock > 0, f'{case} wrong case clock')
        stages = _real_case_pin(private, case, cases[case], record, pinned_cases[case]) if pinned_cases else None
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
            raw = artifact(private, ref, f'{case} input')
            obs, avail = ref.get('observed_ms'), ref.get('available_ms')
            stage = ref.get('stage') if stages else None
            require(not stages or stage in stages, f'{case} input without pinned dispatch')
            cutoff = stages[stage]['clock_ms'] if stages else clock
            require(type(obs) is int and type(avail) is int and 0 <= obs <= avail <= cutoff, f'{case} future evidence')
            if stages:
                receipt = json.loads(artifact(private, ref.get('receipt'), f'{case} input receipt'))
                require((receipt.get('case'), receipt.get('stage'), receipt.get('observed_ms'),
                         receipt.get('available_ms'), receipt.get('artifact_sha256')) == (case, stage, obs, avail, sha(raw))
                        and receipt.get('basis') in ('original_receipt', 'original_acquisition', 'qualified_reconstruction')
                        and bool(receipt.get('reviewer'))
                        and (receipt.get('basis') != 'qualified_reconstruction' or bool(receipt.get('limitations'))),
                        f'{case} fabricated or unqualified input timing')
        require(len(inputs) == len({ref['path'] for ref in inputs}), f'{case} duplicate inputs')
    return fixtures


def score(cases, private, blind, synthetic, *, clocks_path=None, clocks_sha256=None,
          gate_proofs_path=None, gate_proofs_sha256=None):
    separate(private, blind)
    key = json.loads((private / 'assignments.json').read_bytes())
    grades = json.loads((blind / 'scores.json').read_bytes())
    ids = {row['id']: row for row in key}
    expected = assignments(cases)
    require(len(ids) == len(key) == len(expected) and
            {(row['case'], row['rep'], row['arm']) for row in key} == expected, 'duplicate or incomplete assignments')
    require(len(grades) == len(expected) and {row['id'] for row in grades} == ids.keys(), 'duplicate or incomplete grades')
    fixtures = validate_fixtures(cases, private, synthetic, clocks_path=clocks_path, clocks_sha256=clocks_sha256)
    gate_proofs = None
    if not synthetic:
        approvals = _pinned_json(gate_proofs_path, gate_proofs_sha256, 'real assignment gate evidence')
        gate_proofs = approvals.get('assignments')
        require(approvals.get('schema') == 'jackal-session02-gate-attestation-v1'
                and isinstance(gate_proofs, dict) and gate_proofs.keys() == ids.keys(), 'real gate evidence incomplete')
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
                if gate_proofs is not None:
                    proof = json.loads(artifact(private, gate_proofs[row['id']].get(gate), f'{gate} proof'))
                    require((proof.get('assignment'), proof.get('case'), proof.get('case_ms'),
                             proof.get('gate'), proof.get('result'), proof.get('review_evidence_sha256'))
                            == (row['id'], case, fixture['case_ms'], gate, wanted, row['evidence']['sha256'])
                            and bool(proof.get('reviewer')), f'{gate} false or unbound proof')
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
    validation = sub.add_parser('validate-fixtures')
    validation.add_argument('--private', type=Path, required=True)
    for command in (validation, sub.choices['score']):
        command.add_argument('--clocks-path', type=Path)
        command.add_argument('--clocks-sha256')
        command.add_argument('--synthetic', action='store_true')
    sub.choices['score'].add_argument('--gate-proofs-path', type=Path)
    sub.choices['score'].add_argument('--gate-proofs-sha256')
    args = parser.parse_args()
    kit = archive_files(args.kit)
    verify(kit)
    if args.operation == 'stage':
        result = stage(kit, args.repo.resolve(), args.commit, args.out.resolve())
    else:
        cases = case_roster(kit)
        if args.operation == 'plan':
            result = plan(cases, args.private.resolve(), args.blind.resolve())
        else:
            clocks = dict(clocks_path=args.clocks_path, clocks_sha256=args.clocks_sha256)
            if args.operation == 'validate-fixtures':
                records = validate_fixtures(cases, args.private.resolve(), args.synthetic, **clocks)
                result = {'validated_cases': len(records), 'synthetic_only': args.synthetic}
            else:
                result = score(cases, args.private.resolve(), args.blind.resolve(), args.synthetic, **clocks,
                               gate_proofs_path=args.gate_proofs_path, gate_proofs_sha256=args.gate_proofs_sha256)
    print(json.dumps(result, indent=2, allow_nan=False))


if __name__ == '__main__':
    main()
