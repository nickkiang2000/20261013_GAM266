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
