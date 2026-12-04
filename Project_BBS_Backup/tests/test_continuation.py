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
  with self.assertRaises(ValueError):digest_jobs.handle(app,request,data)

if __name__=='__main__':unittest.main()
