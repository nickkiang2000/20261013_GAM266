"""Credential-free traversal cursors, written only by normal download jobs."""
import json,secrets,sqlite3,time
from contextlib import closing
from pathlib import Path
from hashlib import sha256

FIELDS={'paths','excluded_paths','backup_mode','all','first','last','direction','selected_indices','capture_mode'}
def schema(db):
 db.execute('CREATE TABLE IF NOT EXISTS download_continuations(site TEXT,board TEXT,kind TEXT,id TEXT,config TEXT,progress TEXT,completed INTEGER,updated REAL,PRIMARY KEY(site,board,kind))')
 db.execute('CREATE TABLE IF NOT EXISTS continuation_snapshots(task TEXT,path TEXT,data TEXT,PRIMARY KEY(task,path))')
 db.execute('CREATE TABLE IF NOT EXISTS continuation_items(task TEXT,path TEXT,fingerprint TEXT,PRIMARY KEY(task,path))')
 db.execute('CREATE TABLE IF NOT EXISTS continuation_directories(task TEXT,path TEXT,signature TEXT,PRIMARY KEY(task,path))')

def read(db,site,board,kind):
 if not db.execute("SELECT 1 FROM sqlite_master WHERE name='download_continuations'").fetchone():return None
 row=db.execute('SELECT id,config,progress,completed FROM download_continuations WHERE site=? AND board=? AND kind=?',(site,board,kind)).fetchone()
 if not row or row[3]:return None
 return dict(id=row[0],config=json.loads(row[1]),progress=json.loads(row[2]))

def pending(folder,site,board,kind):
 file=Path(folder)/'articles.sqlite3'
 if not file.is_file():return None
 with closing(sqlite3.connect(file.as_uri()+'?mode=ro',uri=True)) as db:return read(db,site,board,kind)

class Cursor:
 def __init__(self,db,site,board,kind,config=None,task_id=None):
  self.db=db;self.scope=(site,board,kind)
  with db:
   schema(db)
   if task_id:
    row=read(db,*self.scope)
    if not row or row['id']!=task_id:raise ValueError('接續任務已變動或已完成，請重新查詢')
    self.id=row['id'];self.config=row['config'];self.progress=row['progress']
   else:
    self.id=secrets.token_urlsafe(18);self.config={k:v for k,v in (config or {}).items() if k in FIELDS};self.progress={'position':0}
    old=db.execute('SELECT id FROM download_continuations WHERE site=? AND board=? AND kind=?',self.scope).fetchone()
    if old:
     db.execute('DELETE FROM continuation_snapshots WHERE task=?',old);db.execute('DELETE FROM continuation_items WHERE task=?',old);db.execute('DELETE FROM continuation_directories WHERE task=?',old)
    db.execute('INSERT OR REPLACE INTO download_continuations VALUES(?,?,?,?,?,?,0,?)',(*self.scope,self.id,json.dumps(self.config),json.dumps(self.progress),time.time()))
  self.items=dict(db.execute('SELECT path,fingerprint FROM continuation_items WHERE task=?',(self.id,)))
  self.directories=dict(db.execute('SELECT path,signature FROM continuation_directories WHERE task=?',(self.id,)))
 def update(self,**fields):
  self.progress.update(fields)
  with self.db:self.db.execute('UPDATE download_continuations SET progress=?,updated=? WHERE id=?',(json.dumps(self.progress),time.time(),self.id))
 def finish(self):
  with self.db:self.db.execute('UPDATE download_continuations SET completed=1,updated=? WHERE id=?',(time.time(),self.id))
 def check_directory(self,parent,nodes):
  from digest_archive import fingerprint
  fields='path kind title editor source_date marker'.split()
  snap=[{k:n.get(k,'') for k in fields} for n in nodes]
  signature=lambda rows:sha256(json.dumps([(n['path'],fingerprint(n),n.get('marker','')) for n in rows]).encode()).hexdigest()
  previous=self.directories.get(parent);current=signature(snap)
  def relevant(n):
   path=n['path'];included=self.config.get('paths') or [];excluded=self.config.get('excluded_paths') or []
   return not any(path==p or path.startswith(p+'-') for p in excluded) and (not included or any(path==p or path.startswith(p+'-') or p.startswith(path+'-') for p in included))
  def identity(n):
   # The station-generated i-index date is not the identity of another task.
   generated=n['kind']=='index' or self.scope[0]=='CCNS' and n['kind']=='article' and n['editor']=='[尋夢使者]' and '精華區索引' in n['title'] and '精華區異動' not in n['title']
   return tuple(n[k] for k in fields if not (k=='source_date' and parent=='' and generated))
  if previous is not None and previous!=current:
   row=self.db.execute('SELECT data FROM continuation_snapshots WHERE task=? AND path=?',(self.id,parent)).fetchone()
   old=json.loads(row[0]) if row else None
   if old is None and self.db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_entries'").fetchone():
    cached=[dict(zip(fields,r)) for r in self.db.execute('SELECT '+','.join(fields)+' FROM digest_entries WHERE site=? AND board=? AND parent=? ORDER BY ordinal',(*self.scope[:2],parent))]
    # Offline-only restored rows were not part of the original online scan.
    if self.db.execute("SELECT 1 FROM sqlite_master WHERE name='digest_recovered_entries'").fetchone():
     restored={r[0] for r in self.db.execute('SELECT path FROM digest_recovered_entries WHERE site=? AND board=?',self.scope[:2])}
     cached=[n for n in cached if n['path'] not in restored]
    # Legacy cursors can be upgraded only from their exact original snapshot.
    if signature(cached)==previous:old=cached
   if old is None:raise ValueError('接續目錄已變動：'+(parent or '根目錄')+'；缺少原始核對資料，進度仍保留')
   before={n['path']:identity(n) for n in old if relevant(n)};after={n['path']:identity(n) for n in snap if relevant(n)}
   changed=sorted(p for p in set(before)|set(after) if before.get(p)!=after.get(p))
   if changed:
    self.update(blocked_directory_change=dict(parent=parent,paths=changed))
    raise ValueError('接續目錄已變動：'+', '.join(changed)+'；僅列本次範圍內變動，接續進度仍保留')
  with self.db:
   self.db.execute('INSERT OR REPLACE INTO continuation_directories VALUES(?,?,?)',(self.id,parent,current))
   self.db.execute('INSERT OR REPLACE INTO continuation_snapshots VALUES(?,?,?)',(self.id,parent,json.dumps(snap,ensure_ascii=False)))
  self.directories[parent]=current
 def done(self,node):
  from digest_archive import fingerprint
  self.items[node['path']]=fingerprint(node)
  with self.db:self.db.execute('INSERT OR REPLACE INTO continuation_items VALUES(?,?,?)',(self.id,node['path'],self.items[node['path']]))
  self.update(position=len(self.items),last_processed=node['path'],active=None)
 def skipped(self,node):
  from digest_archive import fingerprint
  return self.items.get(node['path'])==fingerprint(node)
