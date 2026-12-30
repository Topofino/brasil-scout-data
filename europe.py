"""Additional ESPN men's club competitions. Preserve known appearances on partial refreshes."""
import json,sys
from pathlib import Path
from datetime import date,timedelta
from concurrent.futures import ThreadPoolExecutor
import espn_tracker as api
LEAGUES=dict(zip("por.1 ned.1 tur.1 bel.1 sco.1 gre.1 aut.1 rus.1 den.1 swe.1 nor.1 eng.2 esp.2 ger.2 ita.2 fra.2 ned.2 sco.2 eng.3 eng.4 eng.5".split(),
"Primeira Liga|Eredivisie|Süper Lig|Belgian Pro League|Scottish Premiership|Greek Super League|Austrian Bundesliga|Russian Premier League|Danish Superliga|Allsvenskan|Eliteserien|Championship|La Liga 2|2. Bundesliga|Serie B|Ligue 2|Eerste Divisie|Scottish Championship|League One|League Two|National League".split('|')))
CUPS=dict(zip("eng.fa eng.league_cup esp.copa_del_rey ger.dfb_pokal ita.coppa_italia fra.coupe_de_france ned.cup sco.tennents sco.cis por.taca.portugal uefa.super_cup uefa.champions_qual uefa.europa_qual uefa.europa.conf_qual esp.super_cup ita.super_cup fra.super_cup ger.super_cup eng.charity ned.supercup eng.trophy sco.challenge".split(),
"FA Cup|EFL Cup|Copa del Rey|DFB-Pokal|Coppa Italia|Coupe de France|KNVB Cup|Scottish Cup|Scottish League Cup|Taça de Portugal|UEFA Super Cup|Champions League qualifying|Europa League qualifying|Conference League qualifying|Spanish Super Cup|Italian Super Cup|French Super Cup|German Super Cup|Community Shield|Johan Cruyff Shield|EFL Trophy|Scottish Challenge Cup".split('|')))
EXTRA={**LEAGUES,**CUPS}
def fetch(start,end):
    api.COMPS.update(EXTRA)
    def board(pair): 
        sl,day=pair
        url=f'{api.ESPN}/{sl}/scoreboard?dates={day:%Y%m%d}'
        return sl,api.get(url)
    def game(job):
        sl,e=job
        day=e['date'][:10]
        try:
            return [p for p in api.process_event(sl,e,day) if p.pop('nat',None)=='Brazil']
        except (ValueError,KeyError,TypeError,IndexError) as err:
            print(e['id'],err)
            return []
    with ThreadPoolExecutor(6) as pool:
        boards=list(pool.map(board,[(sl,end-timedelta(days=i)) for i in range((end-start).days+1) for sl in EXTRA]))
        jobs=[(sl,e) for sl,s in boards for e in (s or {}).get('events',[]) if e['status']['type'].get('completed')]
        print(start,end,len(jobs),'finished games',flush=True)
        rows=[p for group in pool.map(game,jobs) for p in group]
    if not any(s for _,s in boards):raise RuntimeError('No European scoreboards')
    path=Path(__file__).parent/'data/europe.json'
    prev=json.loads(path.read_text(encoding='utf8')) if path.exists() else {}
    merged={(r['event_id'],r['player_id']):r for r in prev.get('rows',[])+rows}
    data=dict(start=min(prev.get('start',str(start)),str(start)),end=max(prev.get('end',str(end)),str(end)),leagues=list(LEAGUES.values()),cups=list(CUPS.values()),rows=list(merged.values()))
    temp=path.with_suffix('.tmp')
    temp.write_text(json.dumps(data,ensure_ascii=False,separators=(',',':')),encoding='utf8')
    temp.replace(path)
    print(len(rows),api.COUNTS,flush=True)
if __name__=='__main__':
    today=date.today()
    if len(sys.argv)>1:fetch(*map(date.fromisoformat,sys.argv[1:]))
    else:fetch(today-timedelta(days=2),today)

