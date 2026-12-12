"""python -m researcher: explicit, read-only operator commands."""
import time
_CLI_STARTED_MONOTONIC=time.monotonic()
import argparse
import os
from pathlib import Path
from .contracts import ContractError, encode
from .discovery import scan_live, scan_now, smoke, scan_market_research
from .inventory import OwnerOfficialSnapshot
from .contracts import now_utc
from .settings import ROOT, load_config, provider_status, validate_config


def write_report(path, value, *, compact=False):
    import os
    import tempfile
    path = Path(path).absolute()
    root = ROOT / "work"
    if (".." in path.parts or path.suffix != ".json" or not path.is_relative_to(root)
            or any(p.is_symlink() for p in [path, *path.parents])):
        raise ContractError("OUTPUT_MUST_BE_NEW_JSON_UNDER_WORK")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary=None
    try:
        with tempfile.NamedTemporaryFile(mode='w',encoding='utf-8',dir=path.parent,
                prefix='.openbot-report-',suffix='.tmp',delete=False) as stream:
            temporary=Path(stream.name);stream.write(encode(value, compact=compact)+'\n');stream.flush();os.fsync(stream.fileno())
        os.link(temporary,path)  # Atomic publication; existing user files win.
    finally:
        if temporary is not None:temporary.unlink(missing_ok=True)


def main():
    import sys
    for stream in (sys.stdout,sys.stderr):
        if hasattr(stream,'reconfigure'):stream.reconfigure(encoding='utf-8')
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    config = sub.add_parser("config"); config.add_argument("action", choices=["validate"])
    provider = sub.add_parser("provider"); provider.add_argument("action", choices=["status"])
    analytics=sub.add_parser('analytics')
    analytics.add_argument('action',choices=['contracts','local-oracle','qualify-d82-basis'])
    analytics.add_argument('--environment',choices=['CODEX_LOCAL'])
    analytics.add_argument('--symbol',default='BTCUSDT')
    analytics.add_argument('--timeframe',choices=['1h','15m'],default='1h')
    analytics.add_argument('--sample-symbol',action='append',default=[])
    analytics.add_argument('--participation',action='store_true')
    analytics.add_argument('--contract-only',action='store_true',
                           help='check one exact symbol across all three Basis screener windows')
    analytics.add_argument('--output',help='new JSON below work/; never overwrites')
    review = sub.add_parser('review')
    review.add_argument('action',choices=['replay-session3','probe-precursors'])
    review.add_argument('--output',help='new JSON file below work/; never overwrites')
    saved_review = sub.add_parser('archive-review', help='preserve already-supplied file review artifacts offline')
    saved_review.add_argument('source', help='saved run directory or historical transfer ZIP')
    saved_review.add_argument('output', help='ZIP below work/; never overwrites different bytes')
    scan = sub.add_parser("scan"); scan.add_argument("action", choices=["smoke", "now", "live", "qualify"])
    scan.add_argument("--output", help="new JSON file below work/; never overwrites")
    scan.add_argument("--inventory", help="owner-supplied official exchangeInfo JSON")
    scan.add_argument("--inventory-provenance", help="required provenance manifest for --inventory")
    scan.add_argument('--db',help='research metadata SQLite below work/; default work/research-metadata.sqlite')
    scan.add_argument('--json',action='store_true',help='print full machine-readable report instead of the concise research summary')
    replay = scan.add_mutually_exclusive_group()
    replay.add_argument('--replay-archive', help='recompute a saved offline evidence archive')
    scan.add_argument('--archive-output', help='save offline sources and evidence in a new JSON file below work/')
    replay.add_argument('--replay',choices=['retained-session5','synthetic-6b'],
        help='offline sources through the ordinary scan now pipeline; zero provider network')
    scan.add_argument('--qualifications',help='operator-reviewed Local source manifest and hashed oracle proofs under work/')
    scan.add_argument('--native-review-dir',help='historical replay request export below work/; live AI research uses the owner-authorized OpenBot runner')
    scan.add_argument('--native-audit-config',help='opt-in local native read-only receipt paths under work/; never invokes an agent')
    scan.add_argument('--native-wait-seconds',type=int,default=0,help='interactive receipt wait,0..600 seconds; default0')
    scan.add_argument('--native-max-cards',type=int,choices=range(1,5),default=4,help='native input budget,1..4 cards; default4')
    show=sub.add_parser('show');show.add_argument('action',choices=['results','watches','coverage'])
    show.add_argument('--db',default=str(ROOT/'work/research-metadata.sqlite'))
    show.add_argument('--json',action='store_true',help='full saved evidence instead of the readable operator view')
    args = parser.parse_args()
    try:
        direct_started=None;direct_limit=None
        if (args.command=='scan' and args.action in {'now','live','smoke','qualify'}
                and not args.replay and not args.replay_archive):
            from .openbot_runner import bounded_direct_cli,verify_direct_cli_parent
            if 'OPENBOT_DIRECT_PARENT' in os.environ or 'OPENBOT_DIRECT_LOCK_FD' in os.environ:
                direct_started,direct_limit=verify_direct_cli_parent()
            else:
                return bounded_direct_cli(sys.argv[1:],started=_CLI_STARTED_MONOTONIC)
        if args.command == 'archive-review':
            from .saved_review import export_saved_review
            print(encode(export_saved_review(args.source, args.output)))
            return 0
        config = load_config()
        if args.command == "config":
            report = validate_config(config)
        elif args.command == "provider":
            report = provider_status(config)
        elif args.command=='analytics':
            if args.action=='contracts':
                from .engine_capabilities import manifest
                report=manifest(config)
            elif args.action=='qualify-d82-basis':
                from .analytical_probe import qualify_d82_basis
                report=qualify_d82_basis(environment=args.environment,samples=args.sample_symbol,
                                        participation=args.participation, contract_only=args.contract_only)
            else:
                from .analytical_probe import qualify_selected
                report=qualify_selected(environment=args.environment,native_symbol=args.symbol,timeframe=args.timeframe)
            if args.output:write_report(args.output,report)
        elif args.command=='show':
            from .persistence import read_latest_report
            saved=read_latest_report(args.db)
            if not args.json:
                from .discovery import research_summary,watch_summary,coverage_summary
                print({'results':research_summary,'watches':watch_summary,'coverage':coverage_summary}[args.action](saved))
                return 0
            report=saved if args.action=='results' else {args.action:saved.get(
                'active_coin_watchlist' if args.action=='watches' and 'active_coin_watchlist' in saved else
                    args.action if args.action=='watches' else 'research_coverage'),
                'watch_counts':saved.get('watch_counts') if args.action=='watches' else None,
                'mode':saved['mode'],'as_of_utc':saved['completed_at_utc'],'trade_authorization':False}
        elif args.command == 'review':
            from .session4 import replay_session3,probe_precursors
            report=replay_session3() if args.action=='replay-session3' else probe_precursors()
            if args.output:write_report(args.output,report)
        else:
            if args.native_review_dir and (args.action not in {'now','live'} or args.inventory):
                raise ContractError('NATIVE_REVIEW_REQUIRES_ORDINARY_SCAN')
            if (not 0<=args.native_wait_seconds<=600 or (args.native_audit_config or args.native_wait_seconds)
                    and (not args.native_review_dir or args.replay or not args.native_audit_config)):
                raise ContractError('NATIVE_AGENT_AUDIT_REQUIRED')
            if bool(args.inventory) != bool(args.inventory_provenance) or (args.action != "now" and args.inventory):
                raise ContractError("INVENTORY_PROVENANCE_REQUIRED")
            inventory = (OwnerOfficialSnapshot(Path(args.inventory), Path(args.inventory_provenance)).load(now_utc())
                         if args.inventory else None)
            if args.archive_output or args.replay_archive:
                if (args.action != 'now' or args.inventory or args.qualifications
                        or args.native_review_dir or args.db not in (None, ':memory:')
                        or (args.archive_output and not args.replay)):
                    raise ContractError('OFFLINE_REPLAY_SCOPE')
            if args.replay_archive:
                from .replay_archive import reproduce_archive
                report = reproduce_archive(config, args.replay_archive)
            elif args.replay:
                if args.action!='now' or inventory is not None or args.qualifications:raise ContractError('OFFLINE_REPLAY_SCOPE')
                from .replay import retained_session5,synthetic_6b
                adapters = retained_session5(config=config) if args.replay == 'retained-session5' else synthetic_6b()
                api, client, sources, at, _ = adapters
                if args.archive_output:
                    from .replay_archive import make_archive, run_capture, source_snapshot
                    snapshot = source_snapshot(api, sources)
                    report, graph = run_capture(config, adapters)
                    write_report(args.archive_output, make_archive(config, snapshot, report, graph), compact=True)
                else:
                    report = scan_market_research(config=config, api=api, client=client, sources=sources,
                        clock=lambda: at, mode=sources.mode, ledger_path=args.db,
                        native_review_dir=args.native_review_dir, native_max_cards=args.native_max_cards)
            elif args.action in {'now','live'} and inventory is None:
                if args.native_review_dir:
                    raise ContractError('NATIVE_AI_REQUIRES_OPENBOT_OWNER_RUNNER')
                import sys
                from .query_planner import ResearchSources
                sources=ResearchSources.from_file(args.qualifications) if args.qualifications else None
                from .ai_core import AIResearch, Limits
                limits_config=dict(config.get('ai_core',{}))
                if direct_limit is not None:limits_config['absolute_runtime_seconds']=direct_limit
                limits=Limits(**limits_config)
                report=scan_market_research(config=config,ledger_path=args.db,sources=sources,
                    ai_research=AIResearch(limits=limits,absolute_started=direct_started),
                    runtime_remaining=(lambda:max(0,limits.absolute_runtime_seconds-(time.monotonic()-direct_started)))
                        if direct_started is not None else None,
                    progress=lambda stage,seconds:print(f'{stage}: {seconds:.1f}s',file=sys.stderr,flush=True))
            elif args.action == 'qualify':
                from .qualification5 import qualify_core
                report = qualify_core()
            else:
                report = scan_now(inventory=inventory, config=config) if args.action == "now" else smoke()
            if args.output:
                write_report(args.output, report)
        if args.command=='scan' and report.get('schema_version')=='openbot.market-research.v5' and not args.json:
            from .discovery import research_summary
            print(research_summary(report))
        else:print(encode(report))
        return 2 if report.get("operation_status") == "BLOCKED_OR_UNQUALIFIED" else 0
    except (ContractError, OSError) as error:
        from .screening import safe_error
        print(encode({"status": "REJECTED", "reason": safe_error(error) if isinstance(error, ContractError)
                      else "INPUT_OR_OUTPUT_FILE_UNAVAILABLE"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
