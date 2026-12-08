"""Cursor continuity, interrupted bodies, failed-item skipping and identity checks."""
import unittest,tempfile,sqlite3,json
from pathlib import Path
from contextlib import closing
from unittest.mock import Mock,patch
import app,continuation,digest_archive as store
from digest_session import collect
from tests.test_digest import node,listing_screen

class ContinuationTests(unittest.TestCase):
 def setUp(self):
  self.tmp=self.enterContext(tempfile.TemporaryDirectory());self.root=Path(self.tmp)
  self.enterContext(patch('local_state.LOG_DIRECTORY',self.root/'log'))
 def test_credentials_are_not_persisted_and_pending_reads_are_readonly(self):
  with closing(app.database(self.root)) as db:
   c=continuation.Cursor(db,'PTT2','Fixture','digest',dict(paths=['2'],excluded_paths=['2-1'],backup_mode='fill',user='SECRET_USER',password='SECRET_PASSWORD'))
   c.update(position=2)
  file=self.root/'articles.sqlite3';before=file.read_bytes();pending=continuation.pending(self.root,'PTT2','Fixture','digest')
  self.assertEqual(pending['config'],dict(paths=['2'],excluded_paths=['2-1'],backup_mode='fill'))
  self.assertNotIn(b'SECRET_',before);self.assertEqual(file.read_bytes(),before)
 def transport(self,nodes):
  t=Mock();t.screen=listing_screen(nodes);t.scan.return_value=nodes;t.read_paths=set();t.session._screen.return_value=t.screen;t.is_dir.return_value=True
  t.open.return_value=('article','');t.read.return_value=dict(full_content='body',title='Fixture',ansi_coverage={'total':1,'matched':1},ansi_diagnostics={'reached_end':True},ansi_lines={'0':[['body',['f7']]]})
  return t
 def test_legacy_migration_preserves_tasks_and_progress_for_both_download_types(self):
  file=self.root/'articles.sqlite3'
  with closing(sqlite3.connect(file)) as db:
   db.execute('CREATE TABLE download_continuations(site TEXT,board TEXT,kind TEXT,id TEXT,config TEXT,progress TEXT,completed INTEGER,updated REAL,PRIMARY KEY(site,board,kind))')
   db.execute('CREATE TABLE continuation_items(task TEXT,path TEXT,fingerprint TEXT,PRIMARY KEY(task,path))')
   for kind,config,progress in (
       ('digest',dict(paths=['14','15-5','16'],excluded_paths=['14-1'],backup_mode='fill'),dict(position=2,active='14-5')),
       ('articles',dict(first=10,last=20,direction='oldest',backup_mode='recheck'),dict(position=1,anchor=dict(index=10,aid='fixture')))):
    db.execute('INSERT INTO download_continuations VALUES(?,?,?,?,?,?,0,?)',('CCNS','Fixture',kind,'old-'+kind,json.dumps(config),json.dumps(progress),1))
   db.execute("INSERT INTO continuation_items VALUES('old-digest','14-2','fixture')")
   db.commit()
   for kind in ('digest','articles'):
    before=continuation.pending(self.root,'CCNS','Fixture',kind)
    newer=continuation.Cursor(db,'CCNS','Fixture',kind,dict(backup_mode='fill'))
    tasks=continuation.pending_all(self.root,'CCNS','Fixture',kind)
    self.assertEqual([task['id'] for task in tasks],[before['id'],newer.id])
    original=continuation.Cursor(db,'CCNS','Fixture',kind,task_id=before['id'])
    self.assertEqual(original.config,before['config'])
    self.assertEqual(original.progress,before['progress'])
    if kind=='digest':self.assertEqual(original.items,{'14-2':'fixture'})
    with self.assertRaises(ValueError):continuation.Cursor(db,'CCNS','Fixture',kind)
    with self.assertRaises(ValueError):continuation.Cursor(db,'CCNS','Fixture',kind,replace_id='stale')
    replacement=continuation.Cursor(db,'CCNS','Fixture',kind,replace_id=newer.id)
    self.assertEqual(continuation.pending_all(self.root,'CCNS','Fixture',kind)[0],before)
    replacement.finish()
    self.assertEqual(continuation.pending_all(self.root,'CCNS','Fixture',kind),[before])
 def test_digest_resume_retries_interrupted_article_but_never_reopens_processed_items(self):
  db=sqlite3.connect(':memory:');self.addCleanup(db.close);store.schema(db);nodes=[node('1'),node('2'),node('3')];t=self.transport(nodes)
  cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',dict(paths=[],backup_mode='fill'))
  post=t.read.return_value;t.read.side_effect=[post,ConnectionError('synthetic disconnect')]
  with patch('digest_session.DigestSession',return_value=t),self.assertRaises(ConnectionError):collect(Mock(),db,'PTT2','NickBoy',[],True,lambda:None,lambda *a,**k:None,cursor=cursor)
  resumed=continuation.Cursor(db,'PTT2','NickBoy','digest',task_id=cursor.id);self.assertEqual(resumed.progress['active'],'2')
  fresh=self.transport(nodes)
  with patch('digest_session.DigestSession',return_value=fresh):collect(Mock(),db,'PTT2','NickBoy',[],True,lambda:None,lambda *a,**k:None,cursor=resumed)
  self.assertEqual([c.args[0]['path'] for c in fresh.open.call_args_list],['2','3'])
  self.assertEqual([c.args[0]['path'] for c in fresh.read.call_args_list],['2','3'])
 def test_digest_directory_identity_change_stops_before_opening(self):
  db=sqlite3.connect(':memory:');self.addCleanup(db.close);store.schema(db)
  cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',{});cursor.check_directory('',[node('1')])
  t=self.transport([node('1',title='Changed title')])
  with patch('digest_session.DigestSession',return_value=t),self.assertRaisesRegex(ValueError,'接續目錄已變動'):collect(Mock(),db,'PTT2','NickBoy',[],True,lambda:None,lambda *a,**k:None,cursor=cursor)
  t.open.assert_not_called()
 def test_digest_completed_failure_is_skipped_after_recovery(self):
  db=sqlite3.connect(':memory:');self.addCleanup(db.close);store.schema(db);nodes=[node('1'),node('2'),node('3')];cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',{})
  t=self.transport(nodes);t.open.side_effect=[('article',''),('restricted','no permission'),ConnectionError('cut')]
  with patch('digest_session.DigestSession',return_value=t),self.assertRaises(ConnectionError):collect(Mock(),db,'PTT2','NickBoy',[],True,lambda:None,lambda *a,**k:None,cursor=cursor)
  fresh=self.transport(nodes);resume=continuation.Cursor(db,'PTT2','NickBoy','digest',task_id=cursor.id)
  with patch('digest_session.DigestSession',return_value=fresh):collect(Mock(),db,'PTT2','NickBoy',[],True,lambda:None,lambda *a,**k:None,cursor=resume)
  self.assertEqual([c.args[0]['path'] for c in fresh.open.call_args_list],['3'])
 def test_board_continues_after_processed_failure_and_restarts_unfinished_body(self):
  import PyPtt
  state=dict(saved=0,skipped=0,unresolved=0,timed_samples=0)
  with patch.object(app,'STATE',state),patch.object(PyPtt,'API') as factory,patch.object(app,'BoardSession',side_effect=lambda api:api),patch.object(app.STOP,'is_set',return_value=False),patch.object(app.STOP,'wait',return_value=False),patch('ansi_capture.read_colored_post') as capture:
   api=factory.return_value;api.operations={};api.get_newest_index.return_value=4;api.get_post.side_effect=lambda board,index,query:dict(index=index,aid=f'Test{index:04d}')
   post=dict(full_content='body',title='Fixture',pass_format_check=True,ansi_coverage={'total':1,'matched':1,'colored':0})
   def read(api,board,aid):
    if aid=='Test0002':raise app.ArticleReadError('synthetic failed item')
    if aid=='Test0003':raise ConnectionError('synthetic cut')
    return dict(post,aid=aid)
   capture.side_effect=read
   app.work(dict(mode='new',new_batch=True,site='PTT',board='Fixture',folder=self.tmp,start=1,count=4,direction='oldest',backup_mode='fill',user='dummy',password='synthetic'))
   saved=continuation.pending(self.root,'PTT','Fixture','articles');self.assertEqual(saved['progress']['position'],2)
   self.assertEqual(saved['progress']['active']['index'],3)
   capture.reset_mock();api.get_post.reset_mock();capture.side_effect=lambda api,board,aid:dict(post,aid=aid)
   app.STATE.update(saved=0,skipped=0,unresolved=0,timed_samples=0)
   app.work(dict(mode='continue',continuation_id=saved['id'],site='PTT',board='Fixture',folder=self.tmp,user='dummy',password='synthetic',start=99,count=999,direction='newest',backup_mode='recheck'))
   self.assertEqual(app.STATE['result'],'done')
   self.assertEqual([c.args[2] for c in capture.call_args_list],['Test0003','Test0004'])
   self.assertEqual([c.kwargs['index'] for c in api.get_post.call_args_list],[2,3,4])
   self.assertIsNone(continuation.pending(self.root,'PTT','Fixture','articles'))
   self.assertEqual(app.STATE['direction'],'oldest')

 def test_completed_subtree_is_not_reentered_after_disconnect_on_return_to_parent(self):
  db=sqlite3.connect(':memory:');self.addCleanup(db.close);store.schema(db)
  roots=[node('1','directory')];children=[node('1-1')];cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',dict(paths=['1']))
  t=self.transport(roots);t.scan.side_effect=lambda parent:children if parent else roots
  t.open.side_effect=lambda n:('directory','') if n['kind']=='directory' else ('article','')
  t.back.side_effect=ConnectionError('cut while returning')
  with patch('digest_session.DigestSession',return_value=t),self.assertRaises(ConnectionError):collect(Mock(),db,'PTT2','NickBoy',['1'],True,lambda:None,lambda *a,**k:None,cursor=cursor)
  resumed=continuation.Cursor(db,'PTT2','NickBoy','digest',task_id=cursor.id);fresh=self.transport(roots)
  with patch('digest_session.DigestSession',return_value=fresh):collect(Mock(),db,'PTT2','NickBoy',['1'],True,lambda:None,lambda *a,**k:None,cursor=resumed)
  fresh.scan.assert_called_once_with('');fresh.open.assert_not_called();fresh.read.assert_not_called()
 def test_digest_endpoint_uses_original_scope_and_rejects_stale_task(self):
  import digest_jobs
  from types import SimpleNamespace
  with closing(app.database(app.archive_destination(self.root,'PTT2','NickBoy'))) as db:cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',dict(paths=['2'],excluded_paths=['2-1'],backup_mode='fill',all=''))
  request=SimpleNamespace(path='/digest/start',reply=Mock())
  data=dict(mode='continue',continuation_id=cursor.id,site='PTT2',board='NickBoy',folder=self.tmp,paths='9',all='on',backup_mode='recheck',user='fixture',password='synthetic')
  with patch.object(app,'STATE',dict(running=False)),patch.object(app,'active_rate_limits',return_value={}),patch('digest_jobs.threading.Thread') as thread:
   digest_jobs.handle(app,request,data)
   config=thread.call_args.kwargs['args'][1]
   self.assertEqual((config['paths'],config['excluded_paths'],config['backup_mode'],config['all']),(['2'],['2-1'],'fill',''))
  data['continuation_id']='stale-task'
  digest_jobs.handle(app,request,data)
  self.assertEqual(request.reply.call_args.args[0],409)

if __name__=='__main__':unittest.main()


class ScopedContinuationV312Tests(unittest.TestCase):
 def test_root_index_date_and_unrelated_folder_change_do_not_block_seven(self):
  with closing(sqlite3.connect(':memory:')) as db:
   cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',dict(paths=['7']))
   roots=[node('1','index'),node('6','directory'),node('7','directory')];cursor.check_directory('',roots)
   changed=[dict(roots[0],source_date='12/06/26'),dict(roots[1],title='Other branch changed'),roots[2]]
   cursor.check_directory('',changed)
   self.assertEqual(cursor.progress,dict(position=0))
   with self.assertRaisesRegex(ValueError,'7'):cursor.check_directory('',[changed[0],changed[1],dict(roots[2],title='Actually different seven')])
 def test_all_scope_ignores_only_index_date_not_real_article_change(self):
  with closing(sqlite3.connect(':memory:')) as db:
   cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',dict(paths=[]));roots=[node('1','index'),node('2')];cursor.check_directory('',roots)
   cursor.check_directory('',[dict(roots[0],source_date='12/06/26'),roots[1]])
   with self.assertRaises(ValueError):cursor.check_directory('',[dict(roots[0],source_date='12/06/26'),dict(roots[1],source_date='12/06/26')])
 def test_legacy_snapshot_is_upgraded_only_from_matching_cached_inventory(self):
  with closing(sqlite3.connect(':memory:')) as db:
   store.schema(db);roots=[node('1','index')]+[node(str(i),'directory') for i in range(2,8)];store.save_directory(db,'PTT2','NickBoy','',roots)
   cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',dict(paths=['7']));cursor.check_directory('',roots)
   db.execute('DELETE FROM continuation_snapshots');db.commit()
   resumed=continuation.Cursor(db,'PTT2','NickBoy','digest',task_id=cursor.id)
   resumed.check_directory('',[dict(n,source_date='12/06/26') if n['kind']=='index' else n for n in roots])
   self.assertEqual(db.execute('select count(*) from continuation_snapshots').fetchone()[0],1)
 def test_missing_original_snapshot_does_not_disable_identity_checks(self):
  with closing(sqlite3.connect(':memory:')) as db:
   cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',dict(paths=['7']));cursor.check_directory('',[node('7','directory')]);db.execute('DELETE FROM continuation_snapshots');db.commit()
   with self.assertRaisesRegex(ValueError,'缺少原始'):cursor.check_directory('',[node('7','directory',title='different')])


class OfflineLegacyCursorV312Tests(unittest.TestCase):
 def test_offline_restoration_does_not_poison_legacy_directory_snapshot(self):
  with closing(sqlite3.connect(':memory:')) as db:
   store.schema(db);roots=[node(str(i),'directory') for i in range(1,8)];store.save_directory(db,'PTT2','NickBoy','',roots);children=[node('7-1')];store.save_directory(db,'PTT2','NickBoy','7',children)
   cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',dict(paths=['7']));cursor.check_directory('7',children)
   db.execute('DELETE FROM continuation_snapshots');post=dict(full_content='old source',ansi_coverage=dict(total=1,matched=1),ansi_diagnostics=dict(reached_end=True))
   db.execute('INSERT INTO digest_bodies VALUES(?,?,?,?,?)',('PTT2','NickBoy','7-2','a'*64,json.dumps(post)));db.commit();store.restore_retained(db,'PTT2','NickBoy')
   resumed=continuation.Cursor(db,'PTT2','NickBoy','digest',task_id=cursor.id);resumed.check_directory('7',children)
   with self.assertRaises(ValueError):resumed.check_directory('7',[node('7-1',title='different online source')])


class DirectoryReturnStateV313Tests(unittest.TestCase):
 transport=ContinuationTests.transport
 def test_completed_folder_status_precedes_network_return_and_resume_skips_it(self):
  db=sqlite3.connect(':memory:');self.addCleanup(db.close);store.schema(db)
  roots=[node('1','directory')];child=[node('1-1')];cursor=continuation.Cursor(db,'PTT2','NickBoy','digest',dict(paths=['1']))
  t=self.transport(roots);t.scan.side_effect=lambda parent:child if parent else roots
  t.open.side_effect=lambda n:('directory','') if n['kind']=='directory' else ('article','')
  def cut(title):
   self.assertEqual(store.entries(db,'PTT2','NickBoy')[0]['status'],'listed')
   raise ConnectionError('cut after subtree complete')
  t.back.side_effect=cut
  with patch('digest_session.DigestSession',return_value=t),self.assertRaises(ConnectionError):collect(Mock(),db,'PTT2','NickBoy',['1'],True,lambda:None,lambda *a,**k:None,cursor=cursor)
  self.assertIn('1',cursor.items)
  store.status(db,'PTT2','NickBoy','1','discovered')
  fresh=self.transport(roots);resumed=continuation.Cursor(db,'PTT2','NickBoy','digest',task_id=cursor.id)
  with patch('digest_session.DigestSession',return_value=fresh):collect(Mock(),db,'PTT2','NickBoy',['1'],True,lambda:None,lambda *a,**k:None,cursor=resumed)
  fresh.open.assert_not_called();self.assertEqual(store.entries(db,'PTT2','NickBoy')[0]['status'],'listed')
