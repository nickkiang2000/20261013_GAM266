import hashlib,json,sqlite3,tempfile,unittest,zipfile,re,posixpath
from pathlib import Path
from contextlib import closing
from types import SimpleNamespace
import app,digest_archive as d,archive_output as out
from tests.test_digest import node

class OutputTests(unittest.TestCase):
    def setUp(self):
        self.temp=self.enterContext(tempfile.TemporaryDirectory());self.root=Path(self.temp);self.folder=self.root/'PTT2_Sample';self.folder.mkdir()
        with closing(app.database(self.folder)) as db:
            app.save_article(db,'Sample',dict(aid='Sample01',title='ordinary',pass_format_check=True,full_content='ordinary content'),site='PTT2',source_index=1)
            d.save_directory(db,'PTT2','Sample','',[node('1',title='outside private title'),node('2','directory','Package root')])
            d.save_directory(db,'PTT2','Sample','2',[node('2-1'),node('2-2','directory'),node('2-3')])
            d.save_directory(db,'PTT2','Sample','2-2',[node('2-2-1')])
            for n in d.entries(db,'PTT2','Sample'):
                if n['path'] in ('1','2-1','2-2-1'):d.save_body(db,'PTT2','Sample',n,dict(title=n['title'],full_content='OUTSIDE_SECRET' if n['path']=='1' else 'saved '+n['path'],ansi_lines={},ansi_coverage={'total':1,'matched':1},ansi_diagnostics={'reached_end':True}))
        (self.folder/'index.html').write_text('original index',encoding='utf-8');(self.folder/'keep.bin').write_bytes(b'original data')
    def hashes(self):return {str(p.relative_to(self.folder)):hashlib.sha256(p.read_bytes()).hexdigest() for p in self.folder.rglob('*') if p.is_file()}
    def test_package_preserves_index_title_hint_without_modifying_source(self):
        with closing(app.database(self.folder)) as db:
            raw=next(n for n in d.entries(db,'PTT2','Sample') if n['path']=='2-3')
            with db:
                db.execute("UPDATE digest_entries SET title='',status='empty' WHERE site='PTT2' AND board='Sample' AND path='2-3'")
                db.execute('INSERT INTO digest_title_hints VALUES(?,?,?,?,?,?)',('PTT2','Sample','2-3',raw['fingerprint'],'Index note title','verified-index-fingerprint'))
        before=self.hashes();dest=self.root/'Exports'/'with-title.zip';out.export_package(self.folder,'PTT2','Sample','2',dest)
        self.assertEqual(before,self.hashes())
        with zipfile.ZipFile(dest) as z:self.assertIn('Index note title',z.read('index.html').decode('utf-8'))

    def test_scoped_zip_has_no_outside_data_and_source_is_unchanged(self):
        before=self.hashes();dest=self.root/'Exports'/'subtree.zip';result=out.export_package(self.folder,'PTT2','Sample','2',dest)
        self.assertEqual(before,self.hashes());self.assertEqual(result['saved_articles'],2);self.assertGreater(result['incomplete'],0)
        with zipfile.ZipFile(dest) as z:
            manifest=json.loads(z.read('manifest.json'));self.assertEqual(manifest['root_path'],'2');self.assertFalse(manifest['complete'])
            self.assertEqual({n['path'] for n in manifest['items']},{'2-1','2-2','2-3','2-2-1'})
            names=set(z.namelist());self.assertTrue({'index.html','ReadMe.html','manifest.json'}<=names)
            for name in names:
                self.assertNotIn('.sqlite',name);self.assertNotIn('OUTSIDE_SECRET',z.read(name).decode('utf-8'))
                if not name.endswith('.html'):continue
                for href in re.findall(r'href="([^"#]+)',z.read(name).decode('utf-8')):
                    if '://' in href:continue
                    path=href.split('#')[0].split('?')[0]
                    self.assertIn(posixpath.normpath(posixpath.join(posixpath.dirname(name),path)),names)
    def test_multi_folder_zip_contains_each_root_and_deduplicates_descendants(self):
        with closing(app.database(self.folder)) as db:
            d.save_directory(db,'PTT2','Sample','',[node('1',title='outside private title'),
                             node('2','directory','Package root'),node('3','directory','Second root')])
            d.save_directory(db,'PTT2','Sample','3',[node('3-1')])
            n=next(n for n in d.entries(db,'PTT2','Sample') if n['path']=='3-1')
            d.save_body(db,'PTT2','Sample',n,dict(title=n['title'],full_content='second package body',ansi_lines={},
                                               ansi_coverage={'total':1,'matched':1},ansi_diagnostics={'reached_end':True}))
        before=self.hashes();dest=self.root/'combined.zip'
        result=out.export_package(self.folder,'PTT2','Sample','2，3,2-2,2',dest)
        self.assertEqual(self.hashes(),before)
        self.assertEqual(result['saved_articles'],3)
        with zipfile.ZipFile(dest) as z:
            manifest=json.loads(z.read('manifest.json'))
            self.assertEqual(manifest['root_paths'],['2','3'])
            self.assertEqual([row['path'] for row in manifest['items']],['2','2-1','2-2','2-2-1','2-3','3','3-1'])
            index=z.read('index.html').decode()
            self.assertIn('Package root',index)
            self.assertIn('Second root',index)
            self.assertIn('second package body',z.read('package-search.js').decode())
            self.assertFalse(any('OUTSIDE_SECRET' in z.read(name).decode() for name in z.namelist()))

    def test_zip_rejects_nonfolder_invalid_path_and_existing_output(self):
        for path in ('1','../2','2,3','2,2-1','2,,3'):
            with self.assertRaises(ValueError):out.export_package(self.folder,'PTT2','Sample',path,self.root/'bad.zip')
        dest=self.root/'existing.zip';dest.write_bytes(b'keep')
        with self.assertRaises(ValueError):out.export_package(self.folder,'PTT2','Sample','2',dest)
        self.assertEqual(dest.read_bytes(),b'keep')
    def test_portal_is_sibling_only_and_does_not_modify_any_library(self):
        before=self.hashes();result=out.build_portal(self.root);html=Path(result['file']).read_text(encoding='utf-8')
        self.assertEqual(before,self.hashes());self.assertIn(out.PORTAL_MARKER,html);self.assertIn('PTT2_Sample/index.html?view=list',html);self.assertIn('?view=digest',html)
        out.build_portal(self.root);self.assertEqual(before,self.hashes())
    def test_portal_preserves_preexisting_unrelated_index(self):
        p=self.root/'index.html';p.write_text('DO NOT CHANGE',encoding='utf-8')
        with self.assertRaises(ValueError):out.build_portal(self.root)
        self.assertEqual(p.read_text(encoding='utf-8'),'DO NOT CHANGE')
    def test_http_portal_links_use_scoped_readers_but_saved_page_stays_relative(self):
        output=out.build_portal(self.root);file=Path(output['file']);before=file.read_bytes();application=SimpleNamespace(READERS={})
        transformed=out.portal_for_http(application,self.root,file.read_text(encoding='utf-8'))
        self.assertIn('/reader/',transformed);self.assertEqual(before,file.read_bytes());self.assertEqual(set(application.READERS.values()),{self.folder})

    def test_portal_http_query_links_work_without_rewriting_saved_index(self):
        import threading,urllib.request
        from unittest.mock import patch
        out.build_portal(self.root);before=(self.root/'index.html').read_bytes()
        server=app.LocalHTTPServer(('127.0.0.1',0),app.Handler);thread=threading.Thread(target=server.serve_forever,daemon=True)
        with patch.dict(app.READERS,{'synthetic':self.root},clear=True):
            thread.start()
            try:
                base='http://127.0.0.1:'+str(server.server_port)
                with urllib.request.urlopen(base+'/reader/synthetic/index.html') as response:html=response.read().decode('utf-8')
                href=re.search(r'href="(/reader/[^" ]+\?view=list)"',html)[1]
                with urllib.request.urlopen(base+href) as response:self.assertEqual(response.read(),b'original index')
            finally:server.shutdown();server.server_close();thread.join(2)
        self.assertEqual(before,(self.root/'index.html').read_bytes())

    def test_cancelled_package_preserves_source_and_creates_no_zip(self):
        before=self.hashes();dest=self.root/'Exports'/'cancelled.zip'
        def stop():raise app.DownloadStopped()
        with self.assertRaises(app.DownloadStopped):out.export_package(self.folder,'PTT2','Sample','2',dest,check_stop=stop)
        self.assertEqual(before,self.hashes());self.assertFalse(dest.exists())

    def test_digest_export_progress_cache_and_deleted_page_repair(self):
        from unittest.mock import patch
        import archive
        with closing(app.database(self.folder)) as db:
            archive.export_html(db,self.folder)
            events=[];d.refresh_offline(db,self.folder,'PTT2','Sample',progress=lambda *a:events.append(a))
            self.assertIn(('articles',3,3),events);self.assertEqual(events[-1],('index',3,3))
            with patch('archive.color_article',wraps=archive.color_article) as render:
                d.refresh_offline(db,self.folder,'PTT2','Sample');self.assertEqual(render.call_count,0)
            n=next(n for n in d.entries(db,'PTT2','Sample') if n['path']=='2-1')
            target=self.folder/'digest'/d.article_name('PTT2','Sample',n);target.unlink()
            d.refresh_offline(db,self.folder,'PTT2','Sample');self.assertTrue(target.exists())
    def test_auto_portal_warning_preserves_foreign_home_and_success(self):
        from unittest.mock import patch
        (self.root/'index.html').write_text('foreign homepage',encoding='utf-8')
        with patch.object(app,'STATE',dict(result='done')):
            app.publish_library_portal(self.folder)
            self.assertEqual(app.STATE['result'],'done');self.assertIn('統一首頁未更新',app.STATE['portal_warning'])
        self.assertEqual((self.root/'index.html').read_text(encoding='utf-8'),'foreign homepage')

    def test_http_status_revision_and_large_pending_request(self):
        import threading,urllib.request
        from unittest.mock import patch
        server=app.LocalHTTPServer(('127.0.0.1',0),app.Handler);thread=threading.Thread(target=server.serve_forever,daemon=True)
        with patch.object(app,'STATE',dict(running=False,task_id='test',digest_revision=4,digest_nodes=[{'path':'2-1'}])):
            thread.start()
            try:
                base='http://127.0.0.1:'+str(server.server_port)
                with urllib.request.urlopen(base+'/status?digest=test%3A4') as response:self.assertNotIn('digest_nodes',json.load(response))
                with urllib.request.urlopen(base+'/status?digest=test%3A3') as response:self.assertEqual(json.load(response)['digest_nodes'],[{'path':'2-1'}])
                payload=json.dumps(dict(paths=','.join('2-'+str(i) for i in range(1,4001)))).encode()
                self.assertGreater(len(payload),16384)
                def handle(application,request,data):return request.reply(200,json.dumps({'count':len(data['paths'].split(','))}))
                with patch('digest_jobs.handle',side_effect=handle):
                    req=urllib.request.Request(base+'/digest/start',data=payload,headers={'Origin':base,'X-Token':app.TOKEN,'Content-Type':'application/json'})
                    with urllib.request.urlopen(req) as response:self.assertEqual(json.load(response)['count'],4000)
            finally:server.shutdown();server.server_close();thread.join(2)

    def test_legacy_password_removed_while_account_is_retained(self):
        import local_state
        from unittest.mock import patch
        target=self.root/'form.json';target.write_text(json.dumps({'site':'PTT2','user':'old-account','password':'old-password','board':'Sample'}),encoding='utf-8')
        with patch.object(local_state,'SETTINGS',target):self.assertEqual(local_state.load_preferences(),{'site':'PTT2','user':'old-account','board':'Sample'})
        self.assertEqual(json.loads(target.read_text(encoding='utf-8')),{'site':'PTT2','user':'old-account','board':'Sample'})


class OfflineVersionPackageV312Tests(unittest.TestCase):
 setUp=OutputTests.setUp
 hashes=OutputTests.hashes
 def test_old_version_pointer_survives_zip_without_source_changes(self):
  with closing(app.database(self.folder)) as db:
   n=next(n for n in d.entries(db,'PTT2','Sample') if n['path']=='2-1')
   db.execute("UPDATE digest_entries SET title='new metadata',fingerprint=? WHERE path='2-1'",('z'*64,));db.commit();d.restore_retained(db,'PTT2','Sample')
  before=self.hashes();dest=self.root/'Exports'/'old-version.zip';out.export_package(self.folder,'PTT2','Sample','2',dest)
  self.assertEqual(before,self.hashes())
  with zipfile.ZipFile(dest) as z:
   html=z.read('index.html').decode('utf-8');self.assertIn('離線版本',html)
   self.assertTrue(any('保留的離線舊版本' in z.read(name).decode('utf-8') for name in z.namelist() if name.endswith('.html')))
