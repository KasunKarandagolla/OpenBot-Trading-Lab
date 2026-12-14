"""Offline B0/B1/B2 comparison; print aggregate data only."""
import argparse
from collections import Counter
from dataclasses import fields
from decimal import Decimal as D
import hashlib
import json
from pathlib import Path
from time import perf_counter
from zipfile import ZipFile

from researcher.engine_capabilities import analyze_selected
from researcher.numerics import Bar, normalized_width, relative_quote_volume
from researcher.observations import WIDTHS, iso_seconds
from researcher.structures import swing_references


ARCHIVE_SHA256 = '5949eedb088d757ee73a3ceedd937bf89dd1a77abdbbfb250cc928454f254efe'
DECIMALS = ('open','high','low','close','base_volume','quote_volume','buy_base','buy_quote')


def retained_windows(path):
    with path.open('rb') as f:
        if hashlib.file_digest(f,'sha256').hexdigest()!=ARCHIVE_SHA256:
            raise ValueError('Retained archive hash mismatch')
    with ZipFile(path) as archive:
        report_path=next(n for n in archive.namelist() if n.endswith('/report/report.json'))
        report=json.loads(archive.read(report_path))
    evidence=report['evidence']
    windows={}
    tick={}
    nominations={(r['symbol'],r['timeframe']) for r in evidence.values() if r['kind']=='NOMINATION'}
    names={field.name for field in fields(Bar)}
    for item in evidence.values():
        if item['kind']=='INSTRUMENT':
            tick[item['symbol']]=D(str(item['payload']['identity']['tick_size']))
        if item['kind']!='HISTORY':
            continue
        key=item['symbol'],item['timeframe']
        count=item['payload']['bars']
        if key in windows and len(windows[key][0])>=count:
            continue
        bars=[]
        for dependency in item['depends_on']:
            raw=evidence[dependency]['payload']
            values={k:raw[k] for k in names}
            if any(raw[k] is None for k in DECIMALS):
                raise ValueError('Incomplete retained bar')
            values.update({k:D(str(raw[k])) for k in DECIMALS})
            bars.append(Bar(**values))
        windows[key]=(sorted(bars,key=lambda b:b.open_ms),item['cutoff'])
    return windows,tick,report['as_of'],nominations


def synthetic_windows(population, history_bars=159):
    windows={}
    ticks={}
    end=1793145600
    for tf,width in WIDTHS.items():
        for instrument in range(population):
            name=('BTCUSDT' if instrument==0 else 'ETHUSDT' if instrument==1 else f'FIXTURE{instrument}USDT')
            ticks[name]=D('.01')
            bars=[]
            for i in range(history_bars):
                span=D(3 if i<128 else 1)
                drift=instrument%5-2
                close=D(100)+D(((i+instrument)%12)-6)/2+D(i*drift)/100
                if ((instrument%11==0 and i>=history_bars-7)
                        or (instrument%13==0 and history_bars-12<=i<=history_bars-8)):
                    close+=D(9 if instrument%2==0 else -9)
                quote=close*D(10+i%7)
                available=iso_seconds(end)
                bars.append(Bar(name,tf,(end-(history_bars-i)*width)*1000,close,close+span,close-span,close,
                    D(10+i%7),quote,D(5),close*5,40,'SYNTHETIC_BENCHMARK',available))
            windows[name,tf]=(bars,iso_seconds(end))
    return windows,ticks,iso_seconds(end),set()


def basic_view(bars, benchmark):
    """Transparent equal-input price, range, volume and benchmark comparison."""
    result={'closed_price':bars[-1].close}
    if len(bars)>=17:
        result.update(return16=bars[-1].close/bars[-17].close-1, width16=normalized_width(bars))
        if benchmark is not None:
            result['benchmark_relative16']=(bars[-1].close/bars[-17].close-
                                            benchmark[-1].close/benchmark[-17].close)
    if len(bars)>=33:
        result['quote_rvol32']=relative_quote_volume(bars)
    return result


def evaluate(windows,ticks,as_of,nominations,variant):
    if variant!='baseline':
        from researcher.family_engine import discovery_transitions
    counts=Counter()
    family_counts=Counter()
    event_counts=Counter()
    payload_bytes=0
    start=perf_counter()
    for (symbol,tf),(bars,cutoff) in windows.items():
        bench_name='ETHUSDT' if symbol=='BTCUSDT' else 'BTCUSDT'
        other=windows.get((bench_name,tf))
        bench=other[0][-len(bars):] if other and other[1]==cutoff and len(other[0])>=len(bars) else None
        if bench and bench[0].open_ms!=bars[0].open_ms:
            bench=None
        if variant=='basic':
            counts.update(k for k,v in basic_view(bars,bench).items() if v is not None)
            continue
        if variant in ('baseline','corrected-selected'):
            refs=swing_references(bars,ticks[symbol],as_of=as_of)
            result=analyze_selected(bars,ticks[symbol],cutoff=cutoff,as_of=as_of,references=refs,
                                    benchmark=bench,current_episodes=True)
            rows=result['families']
            event_field='timeline'
            counts['method_records']+=len(result['methods'])
        else:
            result=discovery_transitions(bars,ticks[symbol],cutoff=cutoff,as_of=as_of,benchmark=bench)
            rows=[{'family':k,**v} for k,v in result['families'].items()]
            event_field='events'
            payload_bytes+=len(json.dumps(result,default=str,separators=(',',':')).encode())
        if any(row['status']=='COMPUTED' and row[event_field] for row in rows):
            counts['windows_with_transitions']+=1
            counts['outside_legacy_nominations']+=(symbol,tf) not in nominations
        for row in rows:
            if row['status']=='COMPUTED' and row[event_field]:
                family_counts[row['family']]+=1
                event_counts.update(e['kind'] for e in row[event_field])
    elapsed=perf_counter()-start
    return {'windows':len(windows),'bars':sum(len(b) for b,_ in windows.values()),'seconds':round(elapsed,3),
            'counts':counts,'families_with_events':family_counts,'event_counts':event_counts,
            'transition_payload_bytes':payload_bytes,'market_requests':0}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive',type=Path)
    parser.add_argument('--population',type=int,default=520)
    parser.add_argument('--history-bars',type=int,choices=(159,175),default=159)
    parser.add_argument('--variant',choices=('basic','baseline','corrected-selected','transition'),required=True)
    args=parser.parse_args()
    if args.variant=='baseline' and not args.archive:
        parser.error('B1 uses the original retained windows')
    inputs=retained_windows(args.archive) if args.archive else synthetic_windows(args.population,args.history_bars)
    results=evaluate(*inputs,variant=args.variant)
    print(json.dumps({'data':'retained' if args.archive else 'synthetic','variant':args.variant,**results},
                     indent=2,sort_keys=True))


if __name__=='__main__':
    main()
