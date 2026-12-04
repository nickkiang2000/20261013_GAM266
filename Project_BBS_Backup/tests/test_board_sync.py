"""Bulk list synchronization is local-only and preserves article titles/body."""
import unittest,json,tempfile
from pathlib import Path
from contextlib import closing
from unittest.mock import Mock,patch
import app,board_sync,board_metadata

class BoardSyncTests(unittest.TestCase):
    def post(self):return dict(aid='Sample01',author='SampleUser (demo)',title='original',date='Fri Mar 18 22:53:06 2005',full_content='unchanged original body',pass_format_check=True)
    def snapshot(self,title='original'):
        return dict(board='B.A.95',complete=True,title='board heading',pins=[],rows=[dict(index=42,author='SampleUser',title=title,list_date='03/18',push_number=5,metadata_source='verified_board_list')])
    def test_updates_ratings_without_touching_article_title_or_body(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            app.save_article(db,'B.A.95',self.post(),site='CCNS',source_index=42)
            before=db.execute('SELECT title,body,fetched FROM articles').fetchone()
            stats=board_sync.sync_list_rows(db,'CCNS','B.A.95',self.snapshot())
            saved=app.stored_article(db,'CCNS','B.A.95','Sample01')
            self.assertEqual(stats['matched'],1);self.assertEqual(saved['push_number'],5)
            self.assertEqual(db.execute('SELECT title,body,fetched FROM articles').fetchone(),before)
    def test_genuine_title_change_is_skipped_not_queried_or_renamed(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            old=self.post();app.save_article(db,'B.A.95',old,site='CCNS',source_index=42)
            with patch('ccns_session.CCNSSession.get_post',side_effect=AssertionError('no per-article queries')):
                result=board_sync.sync_list_rows(db,'CCNS','B.A.95',self.snapshot('renamed'))
            self.assertEqual(result['unmatched'],[42]);self.assertEqual(app.stored_article(db,'CCNS','B.A.95','Sample01'),old)
    def test_reply_format_difference_matches_without_rewriting_title(self):
        for title in ('Re: original','Re: Re: original','R: original'):
            with self.subTest(title=title),tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
                post=dict(self.post(),title=title)
                app.save_article(db,'B.A.95',post,site='CCNS',source_index=42)
                result=board_sync.sync_list_rows(db,'CCNS','B.A.95',self.snapshot())
                saved=app.stored_article(db,'CCNS','B.A.95','Sample01')
                self.assertEqual(result['matched'],1);self.assertEqual(saved['title'],title);self.assertEqual(saved['full_content'],post['full_content'])
    def test_previous_verified_list_date_precedes_forwarded_header_date(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            post=dict(self.post(),date='Fri Mar 11 22:53:06 2005',list_date='03/18')
            app.save_article(db,'B.A.95',post,site='CCNS',source_index=42)
            self.assertEqual(board_sync.sync_list_rows(db,'CCNS','B.A.95',self.snapshot())['matched'],1)
    def test_uncertain_author_or_date_never_updates_rating(self):
        for field,value in [('author','AnotherUser'),('list_date','03/19')]:
            with self.subTest(field=field),tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
                old=self.post();app.save_article(db,'B.A.95',old,site='CCNS',source_index=42)
                snap=self.snapshot();snap['rows'][0][field]=value
                result=board_sync.sync_list_rows(db,'CCNS','B.A.95',snap)
                self.assertEqual(result['unmatched'],[42]);self.assertEqual(app.stored_article(db,'CCNS','B.A.95','Sample01'),old)
    def test_blank_station_value_and_missing_row_have_separate_counts(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            app.save_article(db,'B.A.95',self.post(),site='CCNS',source_index=42)
            app.save_article(db,'B.A.95',dict(self.post(),aid='Sample02'),site='CCNS',source_index=43)
            snap=self.snapshot();snap['rows'][0]['push_number']=None
            result=board_sync.sync_list_rows(db,'CCNS','B.A.95',snap)
            self.assertEqual((result['matched'],result['station_blank'],result['missing_rows']),(1,1,1))
    def test_incomplete_or_duplicate_snapshot_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            with self.assertRaises(ValueError):board_sync.sync_list_rows(db,'CCNS','B.A.95',dict(self.snapshot(),complete=False))
            snap=self.snapshot();snap['rows']*=2
            with self.assertRaises(ValueError):board_sync.sync_list_rows(db,'CCNS','B.A.95',snap)
    def test_single_setting_is_authoritative_and_accepts_old_configurations(self):
        self.assertTrue(app.sync_board_info_enabled(dict(sync_board_info=True)))
        self.assertFalse(app.sync_board_info_enabled(dict(sync_board_info=False,refresh_title=True,capture_entrance=True)))
        self.assertTrue(app.sync_board_info_enabled(dict(refresh_board_info=True)))
        self.assertFalse(app.sync_board_info_enabled({}))
    def test_bulk_thousand_reply_rows_have_zero_station_queries(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            rows=[]
            with db:
                for index in range(1,1001):
                    post=dict(self.post(),aid=f'{index:08d}',title=f'Re: sample {index}')
                    app.save_article(db,'B.A.95',post,site='CCNS',source_index=index,commit=False)
                    rows.append(dict(index=index,author='SampleUser',title=f'sample {index}',list_date='03/18',push_number=1,metadata_source='verified_board_list'))
            session=Mock();session.capture_board_metadata.return_value=dict(self.snapshot(),rows=rows)
            session.get_post.side_effect=AssertionError('bulk ratings must not query AIDs')
            with patch.object(app,'STATE',{}):app.refresh_board_info(session,db,'CCNS','B.A.95',Mock(),capture_only=True)
            session.get_post.assert_not_called();session.read_colored_post.assert_not_called()
            self.assertEqual(db.execute("SELECT count(*) FROM articles WHERE title LIKE 'Re: %'").fetchone()[0],1000)
    def test_legacy_title_restore_requires_marked_provenance_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            for aid,source in [('Sample01','verified_board_list'),('Sample02','other')]:
                app.save_article(db,'B.A.95',dict(self.post(),aid=aid,original_header_title='Re: original',list_metadata_source=source),site='CCNS')
            self.assertEqual(board_sync.restore_article_titles(db),1);self.assertEqual(board_sync.restore_article_titles(db),0)
            self.assertEqual(app.stored_article(db,'CCNS','B.A.95','Sample01')['title'],'Re: original')
            self.assertEqual(app.stored_article(db,'CCNS','B.A.95','Sample02')['title'],'original')
    def test_single_download_menu_replaces_update_checkboxes(self):
        html=Path('web.html').read_text(encoding='utf-8')
        self.assertNotIn('name="sync_board_info"',html)
        self.assertNotIn('id="digest-update"',html)
        self.assertIn('value="metadata"',html)
        for name in ('refresh_title','refresh_pins','capture_entrance'):self.assertNotIn('name="'+name+'"',html)
