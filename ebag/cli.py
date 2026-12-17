import argparse,html,json,logging,os,sys,time
from datetime import datetime,timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from . import summary as digest
from .core import now,prepare,history,evaluate
from .db import Repository
from .crawler import Client
from .notify import SMTP,deliver,operator_alert,pending,recipients,resolve
from .matching import candidates
from .report import render
from .ebag_source import adapt

from .ops import Busy,exclusive,get_slot,put_slot,rotate_backup,tick
from .settings import load as config,load_env

def run(c,db,source=None,send=False,output='data/report.json'):
    if send and source:raise RuntimeError('Sending email from imported/demo data is disabled')
    repo=Repository(db); run_id=repo.start(); started=now(); scanned=added=errors=0; items=[];samples=[];warnings=[]
    try:
        client=None
        if source:raw=json.loads(Path(source).read_text())
        else:
            client=Client(c);raw=client.collect()
            errors=client.stats['parse_error_count']+client.stats['invalid_urls'];samples=list(client.stats['parse_errors'])
            warnings=list(client.stats['warnings'])+drop_warning(repo,client.stats.get('offers_count'))
        if not isinstance(raw,list) or not raw:raise ValueError('Input must contain at least one observation')
        seen=set()
        for record in raw:
            try:
                p=prepare(record); p.setdefault('observed_at',now())
                rule=c.get('storage_rules',{}).get(str(p.get('external_id')), {})
                p.update({k:rule[k] for k in ('storage_verified','shelf_stable') if k in rule})
                dt=datetime.fromisoformat(p['observed_at'])
                if dt.tzinfo is None:raise ValueError('Timezone required')
                if p['identity_hash'] in seen:continue
                seen.add(p['identity_hash'])
                pid,is_new=repo.save(p,run_id); scanned+=1;added+=is_new
                h=history(repo.history(pid,p['unit']),p['observed_at'],c); d=evaluate(p,h,c)
                d['product_matches']=candidates(repo,pid,p,c);items.append((pid,p,d))
            except (KeyError,ValueError,TypeError) as exc:
                errors+=1;samples.append({'id':record.get('external_id') if isinstance(record,dict) else None,'error':repr(exc)[:200]})
        if not items or (errors>=5 and errors>c['crawl'].get('max_parse_error_ratio',.05)*(errors+scanned)):raise RuntimeError(f'{errors} parser errors in {errors+scanned} records: schema drift')
        # Isolated bad records keep the day's valid observations but suppress email.
        repo.conn.commit()
        Path(output).parent.mkdir(parents=True,exist_ok=True)
        Path(output).write_text(json.dumps([{'product_id':pid,'product':p,'assessment':d} for pid,p,d in items],ensure_ascii=False,indent=2))
        render(items,str(Path(output).with_suffix('.html')),client.stats if client else None)
        if client:client.stats['warnings']=warnings
        # Anything doubtful makes the run partial: data is kept, deal mails are not sent.
        status='partial' if errors or warnings else 'success';emails=0;email_error=None
        if send and status=='success':
            # The crawl already succeeded: a mail problem must not erase that fact.
            try:emails=deliver(repo,items,c,SMTP())
            except Exception as exc:email_error=str(exc) or type(exc).__name__
        summaries=0
        if send:
            # Sent on partial runs too: it reports the problem and proves the agent ran.
            try:summaries=digest.send(repo,items,c,SMTP(),{'products':scanned,'errors':errors,'status':status,'started_at':started,'warnings':warnings,'coverage':client.stats if client else None})
            except Exception as exc:email_error=email_error or str(exc) or type(exc).__name__
        repo.finish(run_id,status,scanned,added,errors,{'emails':emails,'summaries':summaries,'email_error':email_error,'source':'import' if source else 'live','coverage':client.stats if client else None,'parser_errors':samples[:20]})
        result={'run':run_id,'status':status,'products':scanned,'errors':errors,'emails':emails,'summaries':summaries,'email_error':email_error,'report':output}
        print(json.dumps(result),flush=True)
        return result
    except Exception as exc:
        exc.run_id=run_id
        repo.conn.rollback();repo.finish(run_id,'failed',scanned,added,errors,{'error':str(exc),'diag':getattr(exc,'diag',None)}); raise
    finally:repo.conn.close()

DROP_RATIO=.5
def drop_warning(repo,count):
    """Offers vary from day to day (3472 on 24.10, 4289 on 24.11), but halving
    overnight points at a parser or page change, not at the shop."""
    row=repo.conn.execute("SELECT json_extract(details_json,'$.coverage.offers_count') FROM crawl_runs WHERE status IN ('success','partial') AND json_extract(details_json,'$.coverage.offers_count') IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    if row and row[0] and count is not None and count<DROP_RATIO*row[0]:
        return [f'Офертите са {count}, а при последния успешен обход бяха {row[0]}. Спадът е необичайно голям.']
    return []

def test_lines(db,report,c):
    """Test mail shows real crawl output, marked so it cannot read as a deal alert."""
    lines=['Тестово съобщение от eBag Price Intelligence. Това не е препоръка за покупка.']
    repo=Repository(db)
    last=repo.conn.execute("SELECT finished_at,products_scanned,parser_errors FROM crawl_runs WHERE status IN ('success','partial') AND json_extract(details_json,'$.source')='live' ORDER BY id DESC LIMIT 1").fetchone()
    repo.conn.close()
    if not last:return lines+['Все още няма успешен live обход.']
    lines.append(f"Последен обход: {last['finished_at'][:16].replace('T',' ')} UTC, {last['products_scanned']} продукта, {last['parser_errors']} грешки при разчитане.")
    try:items=json.loads(Path(report).read_text())
    except FileNotFoundError:return lines
    cheapest=digest.cheapest_by_watch([(x.get('product_id'),x['product'],x['assessment']) for x in items],c)
    if cheapest:
        lines.append('Най-ниска единична цена в момента за продуктите от watchlist. Това са само наблюдения, без историческа оценка:')
        lines+=[f"{key}: {p['name']}, {digest.price(p)} {p.get('url','')}" for key,(p,_) in cheapest.items()]
    return lines

def health(repo):
    last=repo.conn.execute("SELECT * FROM crawl_runs WHERE status<>'running' ORDER BY id DESC LIMIT 1").fetchone()
    # A crawl in progress is not a failure: judge the newest finished live run.
    good_run=repo.conn.execute("SELECT * FROM crawl_runs WHERE status IN ('success','partial') AND json_extract(details_json,'$.source')='live' ORDER BY id DESC LIMIT 1").fetchone()
    db_ok=repo.conn.execute('PRAGMA quick_check').fetchone()[0]=='ok'
    age=(datetime.fromisoformat(now())-datetime.fromisoformat(good_run['finished_at'])).total_seconds() if good_run else None
    good=bool(db_ok and age is not None and age<36*3600)
    smtp_ready=bool(os.environ.get('SMTP_HOST') and os.environ.get('SMTP_FROM'))
    detail=json.loads(last['details_json'] or '{}') if last else {}
    slot=repo.conn.execute('SELECT day,status,attempts,detail FROM scheduled_slots ORDER BY day DESC LIMIT 1').fetchone()
    report={'database':db_ok,'live_crawler_healthy':good,'smtp_configured':smtp_ready,'last_run_status':last['status'] if last else None,'last_error':detail.get('error'),'last_success_at':good_run['finished_at'] if good_run else None,'last_email_error':detail.get('email_error'),'uncertain_notifications':len(pending(repo)),'latest_slot':dict(slot) if slot else None}
    repo.conn.execute('INSERT INTO system_health(checked_at,last_successful_crawl,database_status,email_status,crawler_status,details_json) VALUES(?,?,?,?,?,?)',(now(),report['last_success_at'],'ok' if db_ok else 'failed','configured_not_verified' if smtp_ready else 'unconfigured','healthy' if good else 'stale_or_failed',json.dumps(report)));repo.conn.commit()
    return report

def last_report(repo,output):
    """Items and stats of the newest finished live run, as the daily report needs them."""
    last=repo.conn.execute("SELECT * FROM crawl_runs WHERE status IN ('success','partial') AND json_extract(details_json,'$.source')='live' ORDER BY id DESC LIMIT 1").fetchone()
    if not last:return None,None
    coverage=json.loads(last['details_json']).get('coverage') or {}
    stats={'products':last['products_scanned'],'errors':last['parser_errors'],'status':last['status'],'started_at':last['started_at'],'warnings':coverage.get('warnings') or [],'coverage':coverage}
    return [(x['product_id'],x['product'],x['assessment']) for x in json.loads(Path(output).read_text())],stats

RESEND_MINUTES=(15,60)
class Resend:
    """The crawl finished but the mail server was down: try the report again that day."""
    def __init__(self):self.day=None;self.tries=0;self.next=None
    def due(self,repo,local):
        day=local.date().isoformat();row=get_slot(repo,day)
        if not row or row['status'] not in ('success','partial') or not row['detail'] or row['detail']=='manual run':return False
        if day!=self.day:self.day,self.tries,self.next=day,0,local
        return local>=self.next
    def attempt(self,repo,c,output,local,provider):
        self.tries+=1;self.next=local+timedelta(minutes=RESEND_MINUTES[min(self.tries-1,len(RESEND_MINUTES)-1)])
        items,stats=last_report(repo,output)
        try:sent=digest.send(repo,items,c,provider,stats)
        except Exception as exc:print(f'{now()} report resend {self.tries} failed: {exc}',file=sys.stderr,flush=True);return None
        repo.conn.execute('UPDATE scheduled_slots SET detail=NULL WHERE day=?',(self.day,));repo.conn.commit()
        print(f'{now()} report resent after {self.tries} tries: {sent} sent',flush=True);return sent

def schedule(c,db,send,output):
    """Persisted daily slots survive restart; Europe/Sofia handles DST."""
    with exclusive(db+'.scheduler.lock'):
        resend=Resend()
        repo=Repository(db);backup=c.get('backup',{});print(f"Scheduler started: daily {c['daily_crawl_time']} {c['timezone']}",flush=True)
        def execute():
            # The run lock is held only while crawling, so operator commands stay usable.
            with exclusive(db+'.lock'):return run(c,db,None,send,output)
        while True:
            local=datetime.now(ZoneInfo(c['timezone']));day=local.date().isoformat()
            status=tick(repo,c,execute,local,lambda kind,detail:operator_alert(repo,c,SMTP(),day,kind,detail))
            if status in ('success','partial') and backup.get('enabled',True):
                try:print('Backup: '+str(rotate_backup(repo.conn,backup.get('dir','data/backups'),backup.get('keep',7),day)),flush=True)
                except Exception as exc:print(f'Backup failed: {exc}',file=sys.stderr,flush=True)
            if send and status is None and resend.due(repo,local):resend.attempt(repo,c,output,local,SMTP())
            time.sleep(30)

def main():
    parser=argparse.ArgumentParser(description='eBag Price Intelligence')
    parser.add_argument('command',choices=['init','run','schedule','health','backup','report','smtp-test','notifications','summary'])
    parser.add_argument('--config',default='config/preferences.yaml');parser.add_argument('--db',default=os.environ.get('DATABASE_PATH','data/ebag.sqlite3'))
    parser.add_argument('--import-file');parser.add_argument('--send',action='store_true');parser.add_argument('--output',default='data/report.json')
    parser.add_argument('--resolve',type=int,help='notification id to reconcile');parser.add_argument('--as',dest='outcome',choices=['sent','failed'],help='verdict after checking SMTP logs')
    parser.add_argument('--preview-file',help='summary: also write the HTML email to this file')
    a=parser.parse_args();load_env();c=config(a.config)
    http=logging.getLogger('ebag.http');http.setLevel(logging.INFO)
    if not http.handlers:
        handler=logging.StreamHandler(sys.stderr);handler.setFormatter(logging.Formatter('%(message)s'));http.addHandler(handler)
    if a.import_file and a.db=='data/ebag.sqlite3':a.db='data/demo.sqlite3'
    Path(a.db).parent.mkdir(parents=True,exist_ok=True)
    try:dispatch(a,c)
    except Busy as exc:raise SystemExit(str(exc))

def dispatch(a,c):
    if a.command=='init':Repository(a.db).conn.close();print('Database initialized')
    elif a.command=='run':
        with exclusive(a.db+'.lock'):result=run(c,a.db,a.import_file,a.send,a.output)
        if a.send and not a.import_file:
            # An operator's recovery run satisfies today's slot, so the scheduler does not repeat it.
            repo=Repository(a.db);put_slot(repo,datetime.now(ZoneInfo(c['timezone'])).date().isoformat(),result['status'],detail='manual run');repo.conn.close()
        if result['status']!='success' or result['email_error']:sys.exit(2)
    elif a.command=='report':
        repo=Repository(a.db);items=[];seen_external=set()
        for row in repo.conn.execute('SELECT h.* FROM price_history h WHERE h.id=(SELECT x.id FROM price_history x WHERE x.product_id=h.product_id ORDER BY x.observed_at DESC,x.id DESC LIMIT 1) ORDER BY h.observed_at DESC,h.id DESC').fetchall():
            raw=json.loads(row['raw_data_json'])
            external=str(raw.get('external_id') or row['product_id'])
            if external in seen_external:continue
            seen_external.add(external)
            # Re-render calculations from original captured source; historical rows remain immutable.
            p=prepare(adapt(raw['source_json'],raw['observed_at']) if raw.get('source_json') else raw);h=history(repo.history(row['product_id'],p['unit']),p['observed_at'],c)
            d=evaluate(p,h,c);d['product_matches']=candidates(repo,row['product_id'],p,c);items.append((row['product_id'],p,d))
        latest=repo.conn.execute("SELECT details_json FROM crawl_runs WHERE status IN ('success','partial') ORDER BY id DESC LIMIT 1").fetchone()
        coverage=(json.loads(latest[0]).get('coverage') or {}) if latest else {}
        Path(a.output).parent.mkdir(parents=True,exist_ok=True)
        Path(a.output).write_text(json.dumps([{'product_id':pid,'product':p,'assessment':d} for pid,p,d in items],ensure_ascii=False,indent=2))
        render(items,str(Path(a.output).with_suffix('.html')),coverage);repo.conn.commit();repo.conn.close();print('HTML report generated')
    elif a.command=='smtp-test':
        if not a.send:raise SystemExit('Use --send to explicitly request a test message')
        try:
            lines=test_lines(a.db,a.output,c)
            for recipient in recipients(c):SMTP().send(recipient,'eBag: проверка на email известията','\n\n'.join(lines),'<html><body>'+''.join('<p>'+html.escape(x)+'</p>' for x in lines)+'</body></html>')
        except Exception as exc:raise SystemExit(f'SMTP test failed: {exc}')
        print('SMTP accepted test message; check recipient inbox/spam')
    elif a.command=='summary':
        # From the latest report, without crawling: preview, or --send for today's digest.
        repo=Repository(a.db)
        items,stats=last_report(repo,a.output)
        if items is None:raise SystemExit('No successful live crawl yet')
        try:
            if a.send:print(f'Summaries sent: {digest.send(repo,items,c,SMTP(),stats)}')
            else:
                subject,text,markup=digest.build(items,c,stats,digest.local_today(c))
                if a.preview_file:Path(a.preview_file).write_text(markup,encoding='utf-8');print(f'HTML preview: {a.preview_file}')
                print(subject+'\n\n'+text)
        except Exception as exc:raise SystemExit(f'Summary failed: {exc}')
        finally:repo.conn.close()
    elif a.command=='notifications':
        repo=Repository(a.db)
        if a.resolve is not None:
            if not a.outcome:raise SystemExit('Use --as sent or --as failed')
            changed=resolve(repo,a.resolve,a.outcome);repo.conn.close()
            if not changed:raise SystemExit('No pending notification with this id')
            print('Notification resolved')
        else:print(json.dumps(pending(repo),ensure_ascii=False,indent=2));repo.conn.close()
    elif a.command=='backup':
        import sqlite3
        repo=Repository(a.db);dst=sqlite3.connect(a.output)
        try:repo.conn.backup(dst)
        finally:dst.close();repo.conn.close()
        print('Backup complete')
    elif a.command=='health':
        repo=Repository(a.db);report=health(repo);repo.conn.close()
        print(json.dumps(report,ensure_ascii=False));sys.exit(0 if report['live_crawler_healthy'] else 1)
    else:schedule(c,a.db,a.send,a.output)
if __name__=='__main__':main()
