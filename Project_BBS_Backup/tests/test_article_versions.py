import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import app
from article_frame import ArticleFrame, BEGIN, END
from board_session import ArticleTargetUnit, BoardNavigationError, ArticleStalled
from ansi_capture import CapturedLine, NumberedArticle, read_colored_post
from PyPtt import screens, connect_core


class VersionTests(unittest.TestCase):
    def post(self,body,matched,total):
        return {'aid':'Sample01','full_content':body,'title':'sample','pass_format_check':True,
                'capture_version':app.CAPTURE_VERSION,'ansi_coverage':{'matched':matched,'total':total},
                'ansi_diagnostics':{'reached_end':True}}

    def test_unverified_candidate_never_overwrites_existing_body_or_coverage(self):
        for oldmatched in (1,2):
            with self.subTest(oldmatched=oldmatched),tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
                old=self.post('old\nbody',oldmatched,2);new=self.post('different\nnew\nbody',2,3)
                app.save_article(db,'SampleBoard',old,site='PTT',source_index=3)
                with patch('ansi_capture.read_colored_post',return_value=new),patch.object(app,'STATE',{'saved':0,'skipped':0}):
                    outcome,verified=app.download_article(None,db,'PTT','SampleBoard','Sample01',existing=old,source_index=3)
                self.assertEqual(outcome,'kept_previous_color');self.assertFalse(verified)
                self.assertEqual(app.stored_article(db,'PTT','SampleBoard','Sample01')['full_content'],'old\nbody')
                role,data=db.execute('select role,data from article_revisions r join article_revision_roles t on t.revision_id=r.rowid').fetchone()
                self.assertEqual(role,'candidate');self.assertEqual(json.loads(data)['full_content'],'different\nnew\nbody')
                checks=db.execute('select matched,total from color_line_checks').fetchall()
                self.assertEqual(checks,[(1,2)] if oldmatched==1 else [])

    def test_verified_replacement_saves_previous_version_with_compatible_old_schema(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            db.execute('create table article_revisions(site TEXT,board TEXT,aid TEXT,created REAL,data TEXT)')
            old=self.post('old',0,1);new=self.post('new',1,1)
            app.save_article(db,'SampleBoard',old,site='PTT')
            with patch('ansi_capture.read_colored_post',return_value=new),patch.object(app,'STATE',{'saved':0,'skipped':0}):
                self.assertEqual(app.download_article(None,db,'PTT','SampleBoard','Sample01',existing=old)[0],'saved')
            self.assertEqual(app.stored_article(db,'PTT','SampleBoard','Sample01')['full_content'],'new')
            role,data=db.execute('select role,data from article_revisions r join article_revision_roles t on t.revision_id=r.rowid').fetchone()
            self.assertEqual(role,'previous');self.assertEqual(json.loads(data),old)
            self.assertEqual(len(db.execute('pragma table_info(article_revisions)').fetchall()),5)

    def test_failed_replacement_rolls_back_history_and_body_together(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            old=self.post('old',1,1);new=self.post('new',1,1)
            app.save_article(db,'SampleBoard',old,site='PTT')
            with patch('ansi_capture.read_colored_post',return_value=new),patch.object(app,'STATE',{'saved':0,'skipped':0}),patch.object(app,'save_article',side_effect=RuntimeError('disk failure')):
                with self.assertRaises(RuntimeError):app.download_article(None,db,'PTT','SampleBoard','Sample01',existing=old)
            self.assertEqual(app.stored_article(db,'PTT','SampleBoard','Sample01')['full_content'],'old')
            if db.execute("select count(*) from sqlite_master where name='article_revisions'").fetchone()[0]:
                self.assertEqual(db.execute('select count(*) from article_revisions').fetchone()[0],0)

    def test_safe_page_retry_uses_24_rows_even_without_initial_wrap_marker(self):
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            api=Mock(capture_mode='page',view='list');api.get_post.return_value={'index':3,'aid':'Sample01'}
            observed=[]
            def read(api,board,aid):
                if api.capture_mode=='page':
                    exc=ArticleStalled(99);exc.capture_diagnostics={'numbering':{'wrap_marker_seen':False}};raise exc
                observed.append(api.wrapped_line_retry)
                return self.post('new',1,1)
            with patch('ansi_capture.read_colored_post',side_effect=read),patch.object(app,'STATE',{'saved':0,'skipped':0}),patch.object(app.STOP,'is_set',return_value=False):
                app.download_article(api,db,'PTT','SampleBoard','Sample01',source_index=3,checkpoint=True)
            self.assertEqual(observed,[True]);self.assertFalse(api.wrapped_line_retry)
            self.assertEqual(api.capture_mode,'page')
