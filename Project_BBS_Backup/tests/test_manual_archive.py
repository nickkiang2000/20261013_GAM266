"""Synthetic CCNS manual import identity and version preservation tests."""
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import json
import tempfile
import unittest
import app
import archive
import issue_records
from manual_archive import prepare_ansi_article, store_ansi_article

class CCNSManualTests(unittest.TestCase):
    def raw(self, board='SBulletin'):
        return ('\x1b[37;44m作者 SampleUser (demo) 站內 '+board+'\n標題 [test] copied article\n時間 Fri Mar 18 22:53:06 2005\x1b[0m\n0m original text').encode('utf-8')
    def prepare(self, **kw):
        return prepare_ansi_article(self.raw(),kw.pop('board','B.A.95'),site=kw.pop('site','CCNS'),index=42,aid='Sample01',filename=kw.pop('filename','CCNS_B.A.95_42_Sample01.ans'),**kw)
    def test_forwarded_header_keeps_source_and_target_separate(self):
        post=self.prepare()
        self.assertEqual(post['author'],'SampleUser (demo)')
        self.assertEqual(post['original_header_board'],'SBulletin')
        self.assertEqual(post['manual_ansi']['target_board'],'B.A.95')
        self.assertTrue(post['manual_ansi']['forwarded'])
        self.assertIn('站內 SBulletin',post['full_content'])
        self.assertIn('0m original text',post['full_content'])
        self.assertTrue(post['ansi_lines'])
    def test_same_board_station_header_needs_no_filename(self):
        post=prepare_ansi_article(self.raw('B.A.95'),'B.A.95',site='CCNS',index=42,aid='Sample01')
        self.assertFalse(post['manual_ansi']['identity_from_filename'])
    def test_mismatch_requires_exact_target_filename(self):
        for name in ('','CCNS_B.A.95_43_Sample01.ans','PTT2_B.A.95_42_Sample01.ans','CCNS_Other_42_Sample01.ans','CCNS_B.A.95_42_Sample02.ans'):
            with self.subTest(name=name),self.assertRaises(ValueError):self.prepare(filename=name)
    def test_ptt_cannot_bypass_board_mismatch_with_filename(self):
        with self.assertRaises(ValueError):self.prepare(site='PTT2',board='Target',filename='PTT2_Target_42_Sample01.ans')
    def test_big5uao_is_preserved_without_replacement(self):
        from PyPtt import screens
        raw=self.raw('B.A.95').decode().encode('big5uao')
        post=prepare_ansi_article(raw,'B.A.95',site='CCNS',index=42,aid='Sample01')
        self.assertEqual(post['manual_ansi']['encoding'],'Big5-UAO')
        self.assertEqual(post['manual_ansi']['decode_replacements'],0)
    def test_missing_header_accepts_ccns_filename_but_not_wrong_identity(self):
        raw=b'author'
        with self.assertRaises(ValueError):prepare_ansi_article(raw,'B.A.95',site='CCNS',index=42,aid='Sample01',filename='CCNS_B.A.95_42_Sample01.ans')
        raw='作者 SampleUser (demo)\n標題 test\n時間 test\nbody'.encode()
        self.assertTrue(prepare_ansi_article(raw,'B.A.95',site='CCNS',index=42,aid='Sample01',filename='CCNS_B.A.95_42_Sample01.ans')['manual_ansi']['identity_from_filename'])
    def test_store_requires_matching_issue_and_preserves_raw_on_auto_replacement(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            folder=Path(tmp);post=self.prepare();raw=self.raw()
            with self.assertRaises(ValueError):store_ansi_article(db,raw,post,folder,'CCNS','B.A.95',42,'Sample01',save_article=app.save_article)
            issue_records.record(db,'CCNS','B.A.95',42,'Sample01','synthetic');db.commit()
            original=store_ansi_article(db,raw,post,folder,'CCNS','B.A.95',42,'Sample01',save_article=app.save_article)
            self.assertEqual(original.read_bytes(),raw)
            old=app.stored_article(db,'CCNS','B.A.95','Sample01')
            new=dict(aid='Sample01',full_content='verified body',pass_format_check=True,ansi_coverage=dict(matched=1,total=1),ansi_diagnostics=dict(reached_end=True))
            api=SimpleNamespace(read_colored_post=lambda *a:dict(new))
            with patch.object(app,'STATE',dict(saved=0,skipped=0)):
                self.assertEqual(app.download_article(api,db,'CCNS','B.A.95','Sample01',source_index=42,existing=old),('saved',True))
            self.assertEqual(original.read_bytes(),raw)
            self.assertTrue(json.loads(db.execute('SELECT data FROM article_revisions').fetchone()[0])['manual_ansi'])
            page=archive.color_article('CCNS','B.A.95','test',old,old['full_content'],'')
            self.assertIn('SBulletin',page)


class DigestManualTests(unittest.TestCase):
    def setUp(self):
        import digest_archive as d
        from tests.test_digest import node
        self.folder=Path(self.enterContext(tempfile.TemporaryDirectory()))/'PTT2_Fixture'
        self.db=self.enterContext(closing(app.database(self.folder)))
        d.schema(self.db);d.save_directory(self.db,'PTT2','Fixture','',[node('1','directory')])
        d.save_directory(self.db,'PTT2','Fixture','1',[node('1-1')]);self.db.commit()
        self.node=d.entries(self.db,'PTT2','Fixture')[1]
        self.raw='\x1b[31m原始無版頭正文\x1b[0m\n第二行'.encode()
        self.payload=dict(content_kind='digest',root=str(self.folder.parent),folder=str(self.folder),site='PTT2',board='Fixture',
            path='1-1',fingerprint=self.node['fingerprint'],filename='PTT2_Fixture_digest_1-1.ans',file=__import__('base64').b64encode(self.raw).decode())
        self.enterContext(patch.object(app,'STATE',dict(running=False)))
        self.enterContext(patch('local_state.LOG_DIRECTORY',self.folder.parent/'log'))
    def prepare(self,raw=None,filename='PTT2_Fixture_digest_1-1.ans'):
        from manual_archive import prepare_digest_ansi
        return prepare_digest_ansi(raw or self.raw,'PTT2','Fixture',self.node,filename=filename)
    def store(self,post=None,raw=None):
        from manual_archive import store_digest_ansi
        return store_digest_ansi(self.db,raw or self.raw,post or self.prepare(),self.folder,'PTT2','Fixture','1-1',self.node['fingerprint'])
    def test_headerless_import_is_manual_and_managed_refresh_preserves_content(self):
        import digest_archive as d
        from manual_archive import digest_import_targets
        before=self.folder.joinpath('articles.sqlite3').read_bytes()
        preview=app.repair_article(self.payload,commit=False)
        self.assertEqual(before,self.folder.joinpath('articles.sqlite3').read_bytes())
        self.assertEqual(len(digest_import_targets(self.folder.parent)),1)
        result=app.repair_article(dict(self.payload,ticket=preview['ticket']),commit=True)
        post=d.body(self.db,'PTT2','Fixture',self.node)
        self.assertTrue(result['index_url']);self.assertTrue(post['manual_ansi'])
        self.assertNotIn('ansi_coverage',post);self.assertFalse(d.verified_body(post));self.assertTrue(d.retained_body(post))
        self.assertEqual(post['full_content'],'原始無版頭正文\n第二行')
        self.assertEqual((self.folder/post['manual_ansi']['original']).read_bytes(),self.raw)
        self.assertEqual(self.db.execute('SELECT count(*) FROM articles').fetchone()[0],0)
        current=next(n for n in d.entries(self.db,'PTT2','Fixture') if n['path']=='1-1')
        self.assertTrue(current['manual_ansi']);self.assertTrue(current['complete'])
        html=(self.folder/'digest'/d.article_name('PTT2','Fixture',self.node)).read_text(encoding='utf-8')
        self.assertIn('人工 ANSI 匯入',html);self.assertNotIn('class="article-metaline"',html)
        self.assertEqual(digest_import_targets(self.folder.parent),[])
    def test_wrong_filename_controls_directory_and_changed_identity_are_rejected(self):
        from manual_archive import check_digest_target
        for name in ('PTT2_Fixture_digest_1-2.ans','PTT_Fixture_digest_1-1.ans','wrong.ans'):
            with self.subTest(name=name),self.assertRaises(ValueError):self.prepare(filename=name)
        with self.assertRaises(ValueError):self.prepare(b'\x1b[2Jbody')
        with self.assertRaises(ValueError):self.prepare(b'  \n  ')
        with self.assertRaises(ValueError):check_digest_target(self.db,'PTT2','Fixture','1',self.node['fingerprint'])
        with self.assertRaises(ValueError):check_digest_target(self.db,'PTT2','Fixture','1-1','0'*64)
    def test_commit_ticket_and_fingerprint_are_rechecked_before_mutating(self):
        import digest_archive as d
        preview=app.repair_article(self.payload,commit=False)
        with self.assertRaises(ValueError):app.repair_article(dict(self.payload,ticket='wrong'),commit=True)
        with self.db:self.db.execute("UPDATE digest_entries SET fingerprint=? WHERE path='1-1'",('0'*64,))
        with self.assertRaises(ValueError):app.repair_article(dict(self.payload,ticket=preview['ticket']),commit=True)
        self.assertEqual(self.db.execute('SELECT count(*) FROM digest_bodies').fetchone()[0],0)
    def test_auto_body_is_never_overwritten_and_manual_versions_survive_auto_replacement(self):
        import digest_archive as d
        from manual_archive import check_digest_target
        original=self.store()
        automatic=dict(capture_version=1,full_content='原始無版頭正文\n第二行',ansi_coverage=dict(matched=2,total=2),ansi_diagnostics=dict(reached_end=True),pass_format_check=True)
        d.save_body(self.db,'PTT2','Fixture',self.node,automatic)
        self.assertEqual(original.read_bytes(),self.raw)
        old=json.loads(self.db.execute('SELECT data FROM digest_body_revisions').fetchone()[0])
        self.assertTrue(old['manual_ansi'])
        self.assertFalse(d.entries(self.db,'PTT2','Fixture')[1]['manual_ansi'])
        with self.assertRaises(ValueError):check_digest_target(self.db,'PTT2','Fixture','1-1',self.node['fingerprint'])
        self.assertEqual(d.body(self.db,'PTT2','Fixture',self.node),automatic)
    def test_failed_automatic_read_keeps_manual_body_and_modified_import_creates_history(self):
        import digest_archive as d
        original=self.store();post=d.body(self.db,'PTT2','Fixture',self.node)
        with self.assertRaises(ValueError):d.save_body(self.db,'PTT2','Fixture',self.node,dict(full_content='partial'))
        self.assertEqual(d.body(self.db,'PTT2','Fixture',self.node),post)
        d.status(self.db,'PTT2','Fixture','1-1','failed','synthetic recheck failed')
        raw='another complete manual body'.encode();self.store(self.prepare(raw),raw)
        self.assertEqual(original.read_bytes(),self.raw)
        self.assertEqual(self.db.execute('SELECT count(*) FROM digest_body_revisions').fetchone()[0],1)

    def test_unverified_directory_is_not_a_manual_import_target(self):
        from manual_archive import check_digest_target
        with self.db:self.db.execute("UPDATE digest_directories SET complete=0 WHERE path='1'")
        with self.assertRaises(ValueError):check_digest_target(self.db,'PTT2','Fixture','1-1',self.node['fingerprint'])
