"""Synthetic ratings identity, empty titles and manual maintenance regressions."""
import json,tempfile,unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
import app,board_sync as s,ccns_session as c,archive_maintenance as m
from article_metadata import posting_date
from manual_archive import prepare_ansi_article

class SyncRecoveryTests(unittest.TestCase):
    def test_empty_list_title_and_count_flags(self):
        for flag,count in [('',None),('01',1),('m02',2),('e04',4)]:
            row=c.list_metadata(flag+' 12/30 SampleUser   Re             ')
            self.assertEqual(row['title'],'');self.assertEqual(row['push_number'],count)
    def test_changed_and_empty_titles_require_matching_aid_and_cache_result(self):
        for title in ('changed',''):
            with self.subTest(title=title),tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
                original=dict(aid='Sample01',author='SampleUser',title='original',date='2005-03-18',full_content='original body',pass_format_check=True)
                app.save_article(db,'SampleBoard',original,site='CCNS',source_index=42)
                row=dict(index=42,author='SampleUser',title=title,list_date='03/18',push_number=5,metadata_source='verified_board_list')
                snapshot=dict(board='SampleBoard',complete=True,rows=[row])
                resolver=Mock(return_value=dict(row,aid='WrongAID'))
                self.assertEqual(s.sync_list_rows(db,'CCNS','SampleBoard',snapshot,resolve_identity=resolver)['unmatched'],[42])
                resolver.return_value=dict(row,aid='Sample01')
                result=s.sync_list_rows(db,'CCNS','SampleBoard',snapshot,resolve_identity=resolver)
                self.assertEqual(result['identity_queries'],1)
                resolver.reset_mock();row['push_number']=9
                result=s.sync_list_rows(db,'CCNS','SampleBoard',snapshot,resolve_identity=resolver)
                resolver.assert_not_called();self.assertEqual(result['cached_identities'],1)
                saved=app.stored_article(db,'CCNS','SampleBoard','Sample01')
                self.assertEqual(saved['push_number'],9);self.assertEqual(saved['title'],'original');self.assertEqual(saved['full_content'],'original body')
                row['title']='changed again'
                self.assertEqual(s.sync_list_rows(db,'CCNS','SampleBoard',snapshot)['unmatched'],[42])
    def test_long_literal_prefix_matches_but_short_prefix_does_not(self):
        self.assertEqual(s.compatible_title('Re: '+'long title '*9,'long title '*8),'clipped_title')
        self.assertIsNone(s.compatible_title('another title','another'))
        self.assertIsNone(s.compatible_title('title',''))
    def test_only_explicit_confirmed_year_annotation_is_displayed(self):
        post=dict(list_date='12/16',date_annotation=dict(kind='user_confirmed_neighbor_year',date='2003-12-16',references=[{},{}]))
        self.assertEqual(posting_date(post)[0],'2003/12/16');self.assertIn('人工確認',posting_date(post)[1])
        post['date']='2004-12-16';self.assertEqual(posting_date(post)[0],'2004/12/16')
        post.pop('date');post['list_date']='12/17';self.assertIn('年份待查',posting_date(post)[0])
    def test_manual_task_closed_only_with_original_hash_body_and_html(self):
        from hashlib import sha256
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            folder=Path(tmp);raw='作者 SampleUser 看板 SampleBoard\n標題 test\n時間 Fri Mar 18 22:53:06 2005\nbody'.encode()
            post=prepare_ansi_article(raw,'SampleBoard',site='PTT2',index=42,aid='Sample01')
            post['aid']='Sample01'
            app.save_article(db,'SampleBoard',post,site='PTT2',source_index=42)
            db.execute("INSERT INTO batch_ranges(site,board,first_index,last_index) VALUES('PTT2','SampleBoard',42,42)");db.commit()
            original=folder/post['manual_ansi']['original'];original.parent.mkdir();original.write_bytes(raw)
            self.assertEqual(m.close_manually_fulfilled_batches(db,folder),[])
            html=folder/'articles'/(sha256(json.dumps(('PTT2','SampleBoard','Sample01')).encode()).hexdigest()+'.html');html.parent.mkdir();html.write_text('body')
            original.write_bytes(raw+b'corrupt');self.assertEqual(m.close_manually_fulfilled_batches(db,folder),[])
            original.write_bytes(raw);self.assertEqual(len(m.close_manually_fulfilled_batches(db,folder)),1)
            self.assertEqual(db.execute('SELECT completed FROM batch_ranges').fetchone()[0],1)
            self.assertEqual(db.execute('SELECT count(*) FROM batch_verified').fetchone()[0],0)
            self.assertEqual(m.close_manually_fulfilled_batches(db,folder),[])
    def test_year_action_preserves_raw_date_and_body_and_requires_neighbors(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            for i,date in [(41,'2003-12-15'),(42,''),(43,'2003-12-17')]:
                app.save_article(db,'SampleBoard',dict(aid=f'{i:08d}',title='test',full_content='raw',date=date,list_date='12/16',pass_format_check=True),site='CCNS',source_index=i)
            m.annotate_confirmed_year(db,'CCNS','SampleBoard',42,2003)
            post=app.stored_article(db,'CCNS','SampleBoard','00000042')
            self.assertEqual((post['date'],post['full_content']),('','raw'))
            self.assertEqual(posting_date(post)[0],'2003/12/16')
            with self.assertRaises(ValueError):m.annotate_confirmed_year(db,'CCNS','SampleBoard',42,2004)

    def test_legacy_cp950_manual_closure_uses_recorded_decoder_without_rewriting(self):
        from hashlib import sha256
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            folder=Path(tmp)
            raw='作者 SampleUser 看板 SampleBoard\n標題 test\n時間 Fri Mar 18 22:53:06 2005\nbody'.encode('cp950')+b'\x81'
            text=raw.decode('cp950',errors='replace')
            post=prepare_ansi_article(text.encode(),'SampleBoard',site='PTT2',index=42,aid='Sample01')
            post['aid']='Sample01';post['manual_ansi'].update(encoding='CP950',decode_replacements=1,original='manual-ansi/'+sha256(raw).hexdigest()+'.ans')
            app.save_article(db,'SampleBoard',post,site='PTT2',source_index=42)
            db.execute("INSERT INTO batch_ranges(site,board,first_index,last_index) VALUES('PTT2','SampleBoard',42,42)");db.commit()
            source=folder/post['manual_ansi']['original'];source.parent.mkdir();source.write_bytes(raw)
            html=folder/'articles'/(sha256(json.dumps(('PTT2','SampleBoard','Sample01')).encode()).hexdigest()+'.html');html.parent.mkdir();html.write_text('body')
            before=db.execute('SELECT data,body FROM articles').fetchall()
            self.assertEqual(len(m.close_manually_fulfilled_batches(db,folder)),1)
            self.assertEqual(db.execute('SELECT data,body FROM articles').fetchall(),before)

    def test_aid_checkpoint_survives_later_connection_failure(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            rows=[]
            for i in (41,42):
                app.save_article(db,'SampleBoard',dict(aid=f'{i:08d}',author='SampleUser',title='header',date='2005-03-18',full_content='body',pass_format_check=True),site='CCNS',source_index=i)
                rows.append(dict(index=i,author='SampleUser',title='changed',list_date='03/18',push_number=3,metadata_source='verified_board_list'))
            def resolve(index):
                if index==42:raise ConnectionError('synthetic disconnect')
                return dict(rows[0],aid='00000041')
            with self.assertRaises(ConnectionError):s.sync_list_rows(db,'CCNS','SampleBoard',dict(board='SampleBoard',complete=True,rows=rows),resolve_identity=resolve)
            self.assertEqual(app.stored_article(db,'CCNS','SampleBoard','00000041')['list_identity']['method'],'aid_query')
            self.assertNotIn('push_number',app.stored_article(db,'CCNS','SampleBoard','00000042'))
