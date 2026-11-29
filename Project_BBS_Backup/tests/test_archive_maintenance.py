"""Private-only fallback evidence, manual dates and runtime shutdown safety."""
from pathlib import Path
from contextlib import closing
from unittest.mock import patch,Mock
from types import SimpleNamespace
import io,json,tempfile,unittest
import app,archive,archive_maintenance as m
from article_metadata import posting_date

class MaintenanceTests(unittest.TestCase):
    def manual(self):return dict(aid='Sample01',author='SampleUser (demo)',title='test',pass_format_check=True,full_content=' 作者 SampleUser (demo) 看板 SampleBoard\n 標題 test\n 時間 Fri Oct 29 02:51:02 2004\noriginal',manual_ansi=dict(encoding='UTF-8',original='manual-ansi/'+'a'*64+'.ans'))
    def test_legacy_inline_fallback_detached_but_manual_body_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db,patch.object(m,'LOG_DIRECTORY',Path(tmp)/'private/log'):
            old=self.manual();old['page_backup']=dict(pages=[dict(rows=[[['private diagnostic',[]]]])])
            app.save_article(db,'SampleBoard',old,site='PTT2',source_index=42)
            archive.export_html(db,Path(tmp))
            saved=app.stored_article(db,'PTT2','SampleBoard','Sample01')
            self.assertEqual(saved['full_content'],old['full_content']);self.assertNotIn('page_backup',saved)
            html=next((Path(tmp)/'articles').glob('*.html')).read_text(encoding='utf-8')
            self.assertNotIn('private diagnostic',html);self.assertIn('original',html)
            self.assertTrue(list((Path(tmp)/'private/log/fallbacks').glob('*.json')))
    def test_legacy_primary_diagnostic_prefers_verified_program_over_manual_history(self):
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db,patch.object(m,'LOG_DIRECTORY',Path(tmp)/'private/log'):
            auto=dict(aid='Sample01',title='test',full_content='verified complete',pass_format_check=True,ansi_coverage=dict(matched=1,total=1),ansi_diagnostics=dict(reached_end=True))
            app.preserve_article_version(db,'PTT2','SampleBoard','Sample01',auto,'previous')
            app.preserve_article_version(db,'PTT2','SampleBoard','Sample01',self.manual(),'previous')
            raw=dict(aid='Sample01',full_content='diagnostic only',pass_format_check=True,capture_status='page_facsimile',page_backup=dict(pages=[]))
            app.save_article(db,'SampleBoard',raw,site='PTT2',source_index=42)
            m.detach_fallbacks(db,Path(tmp));self.assertEqual(app.stored_article(db,'PTT2','SampleBoard','Sample01')['full_content'],'verified complete')
    def test_old_manual_header_date_without_colons_or_date_field(self):
        post=self.manual()
        self.assertEqual(posting_date(post,post['full_content'],site='PTT2',board='SampleBoard',aid='Sample01')[0],'2004/10/29')
    def test_forwarded_manual_date_requires_bound_source_metadata(self):
        post=self.manual();post['full_content']=post['full_content'].replace('看板 SampleBoard','站內 SBulletin')
        self.assertEqual(posting_date(post,post['full_content'],site='CCNS',board='B.A.95',aid='Sample01')[0],'日期待查')
        post['manual_ansi'].update(forwarded=True,identity_from_filename=True,source_board='SBulletin',target_board='B.A.95')
        self.assertEqual(posting_date(post,post['full_content'],site='CCNS',board='B.A.95',aid='Sample01')[0],'2004/10/29')
    def test_inner_forwarded_timestamp_cannot_supply_posting_date(self):
        post=dict(self.manual(),full_content='some other text\n'+self.manual()['full_content'])
        self.assertEqual(posting_date(post,post['full_content'],site='CCNS',board='SampleBoard',aid='Sample01')[0],'日期待查')
    def test_shutdown_rejects_active_job_and_accepts_idle_under_lock(self):
        for active in (True,False):
            with self.subTest(active=active),patch.object(app,'STATE',dict(running=active)),patch.object(app.threading,'Thread') as thread:
                request=object.__new__(app.Handler);request.path='/shutdown';request.server=SimpleNamespace(server_port=18761,shutdown=Mock())
                request.headers={'Origin':'http://127.0.0.1:18761','X-Token':app.TOKEN,'Content-Length':'2'};request.rfile=io.BytesIO(b'{}');request.reply=Mock()
                request.do_POST();self.assertEqual(request.reply.call_args.args[0],409 if active else 200)
                if active:thread.assert_not_called()
                else:thread.return_value.start.assert_called_once()

    def test_manual_import_cannot_replace_a_verified_program_body(self):
        from manual_archive import prepare_ansi_article,store_ansi_article
        import issue_records
        with tempfile.TemporaryDirectory() as tmp,closing(app.database(Path(tmp))) as db:
            auto=dict(aid='Sample01',title='test',full_content='verified complete',pass_format_check=True,ansi_coverage=dict(matched=1,total=1),ansi_diagnostics=dict(reached_end=True))
            app.save_article(db,'SampleBoard',auto,site='PTT2',source_index=42)
            issue_records.record(db,'PTT2','SampleBoard',42,'Sample01','synthetic history');db.commit()
            raw=self.manual()['full_content'].encode('utf-8')
            incoming=prepare_ansi_article(raw,'SampleBoard',site='PTT2',index=42,aid='Sample01')
            original=store_ansi_article(db,raw,incoming,Path(tmp),'PTT2','SampleBoard',42,'Sample01',save_article=app.save_article)
            self.assertEqual(original.read_bytes(),raw)
            self.assertEqual(app.stored_article(db,'PTT2','SampleBoard','Sample01')['full_content'],'verified complete')
            role=db.execute('SELECT role FROM article_revision_roles').fetchone()[0];self.assertEqual(role,'manual')
    def test_version_mismatch_warns_without_replacing_running_program(self):
        with patch.object(app,'existing_downloader_url',return_value='http://127.0.0.1:18761'),patch.object(app,'existing_runtime_version',return_value='vOld'),patch.object(app.webbrowser,'open'),patch.object(app,'serve_local_app') as start,patch('builtins.print') as output:
            app.main();start.assert_not_called()
            self.assertTrue(any('版本不同' in str(call) for call in output.call_args_list))
