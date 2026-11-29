import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch
import app
import board_metadata
import issue_records
from board_session import BoardSession, BoardNavigationError
from PyPtt import command
from scroll_capture import ScrollCapture, painted_key
from ansi_capture import CapturedLine, NumberedArticle
from manual_archive import prepare_ansi_article, store_ansi_article


class InventoryTests(unittest.TestCase):
    def test_color_and_failed_reread_are_deduplicated_and_all_colors_are_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with closing(app.database(root)) as db:
                app.save_article(db,'SampleBoard',{'aid':'Sample01','full_content':'body','pass_format_check':True},site='PTT2',source_index=1)
                issue_records.record(db,'PTT2','SampleBoard',1,'Sample01','讀取失敗')
                issue_records.record(db,'PTT2','SampleBoard',2,'Sample02','讀取失敗')
                db.executemany('insert into color_line_checks values(?,?,?,?,?,?)',[('PTT2','SampleBoard','Sample01',1,1,2),('PTT2','SampleBoard','Sample03',3,2,3)])
                db.commit()
            targets=app.repair_targets(root,'')
            self.assertEqual(len(targets),3)
            one=next(t for t in targets if t['index']==1)
            self.assertTrue(one['has_backup']);self.assertIn('待核色',one['status'])
            self.assertEqual(next(t for t in targets if t['index']==2)['status'],'缺正文')
    def test_manual_replacement_of_pending_color_preserves_original_history(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            old={'aid':'Sample01','full_content':'old body','pass_format_check':True}
            app.save_article(db,'SampleBoard',old,site='PTT2',source_index=1)
            db.execute('insert into color_line_checks values(?,?,?,?,?,?)',('PTT2','SampleBoard','Sample01',1,1,2));db.commit()
            raw='作者  SampleUser  看板 SampleBoard\n標題  example\n正文'.encode()
            post=prepare_ansi_article(raw,'SampleBoard',site='PTT2',index=1,aid='Sample01')
            store_ansi_article(db,raw,post,Path(tmp),'PTT2','SampleBoard',1,'Sample01',save_article=app.save_article)
            self.assertEqual(json.loads(db.execute('select data from article_revisions').fetchone()[0]),old)
            self.assertEqual(db.execute('select count(*) from color_line_checks').fetchone()[0],0)
    def test_stale_index_issue_needs_newer_verified_log_evidence(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            post={'aid':'Sample01','full_content':'body','pass_format_check':True,'ansi_coverage':{'matched':1,'total':1}}
            app.save_article(db,'SampleBoard',post,site='PTT2',source_index=1)
            issue_records.record(db,'PTT2','SampleBoard',1,None,'old network error');db.commit()
            last=db.execute('select last_seen from article_issues').fetchone()[0]
            issue_records.resolve_stale_index_issues(db,({},{}));self.assertEqual(db.execute('select count(*) from article_issues').fetchone()[0],1)
            issue_records.resolve_stale_index_issues(db,({('PTT2','SampleBoard',1,'Sample01'):last+1},{}))
            self.assertEqual(db.execute('select count(*) from article_issues').fetchone()[0],0)
