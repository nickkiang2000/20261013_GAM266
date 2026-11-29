from tests.helpers import PROJECT_ROOT
from pathlib import Path
from unittest.mock import patch
import tempfile
import unittest
import shutil
import subprocess
import sys
import os
import local_state
import check_public_files as review


"""Synthetic tests for private paths, old diagnostics and public packaging."""


class PrivacyTests(unittest.TestCase):
    def test_outputs_are_inside_private(self):
        self.assertEqual(local_state.LOG_DIRECTORY,local_state.private_directory()/'log')
        self.assertEqual(local_state.TEST_DOWNLOAD_DIRECTORY,local_state.private_directory()/'test-downloads')
        self.assertTrue(local_state.LOCK_DIRECTORY.is_relative_to(local_state.private_directory()))

    def test_old_capture_path_redirects_without_opening_arbitrary_paths(self):
        with tempfile.TemporaryDirectory() as tmp,patch.object(local_state,'PROJECT_DIRECTORY',Path(tmp)):
            root=Path(tmp);logs=root/'private/log'
            old=root/'log/readings/example.html'
            self.assertEqual(local_state.resolve_reading_capture(old,logs),logs/'readings/example.json')
            self.assertEqual(local_state.resolve_reading_capture(logs/'readings/example.html',logs),logs/'readings/example.json')
            self.assertIsNone(local_state.resolve_reading_capture(root/'elsewhere/example.html',logs))

    def test_export_is_allowlist_only_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)/'source';root.mkdir();(root/'app.py').write_text('synthetic',encoding='utf-8')
            (root/'private').mkdir();(root/'private/article.txt').write_text('synthetic private data',encoding='utf-8')
            output=Path(tmp)/'export'
            self.assertEqual(review.export_public_sources(root,output,{'app.py'}),1)
            self.assertEqual([p.name for p in output.iterdir()],['app.py'])
            with self.assertRaises(ValueError):review.export_public_sources(root,output,{'app.py'})
            with self.assertRaises(ValueError):review.export_public_sources(root,Path(tmp)/'bad',{'private/article.txt'})

    @unittest.skipUnless(shutil.which('git'),'Git is required for ignore integration')
    def test_private_and_unknown_files_ignored_and_forced_tracking_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            subprocess.run(['git','init','--quiet',str(root)],check=True,capture_output=True)
            shutil.copy2(PROJECT_ROOT/'.gitignore',root/'.gitignore')
            for name in ('private/log/old.log','private/test-downloads/article.html','unexpected.html','new-secrets.json'):
                path=root/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('synthetic',encoding='utf-8')
                result=subprocess.run(['git','check-ignore','--quiet',name],cwd=root,capture_output=True)
                self.assertEqual(result.returncode,0,name)
            (root/'app.py').write_text('synthetic',encoding='utf-8')
            self.assertEqual(subprocess.run(['git','check-ignore','--quiet','app.py'],cwd=root,capture_output=True).returncode,1)
            subprocess.run(['git','add','-f','private/log/old.log'],cwd=root,check=True,capture_output=True)
            self.assertTrue(review.review_git(root,{'app.py'},tracked=True))
            self.assertTrue(review.review_git(root,{'app.py'},staged=True))


    def test_shared_copy_starts_without_private_or_personal_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=PROJECT_ROOT;share=Path(tmp)/'share'
            allowed={line.strip() for line in (root/'public-files.txt').read_text(encoding='utf-8').splitlines() if line.strip() and not line.startswith('#')}
            review.export_public_sources(root,share,allowed)
            if (share/'tests').exists():(share/'tests').rename(Path(tmp)/'development-tests')
            self.assertFalse((share/'tests').exists())
            self.assertFalse((share/'private').exists())
            environment=dict(os.environ,LOCALAPPDATA=str(Path(tmp)/'empty-profile'))
            code="""from pathlib import Path
import app,local_state,archive,threading,urllib.request
assert Path(app.__file__).resolve().parent==Path.cwd().resolve()
assert local_state.load_preferences()=={}
assert not local_state.private_directory().exists()
with archive.archive_lock(app.ROOT/'program-instance'):
    server=app.LocalHTTPServer(('127.0.0.1',0),app.Handler)
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    try:
        with urllib.request.urlopen('http://127.0.0.1:'+str(server.server_port),timeout=5) as response:
            assert response.status==200
            assert 'BBS文章備份程式' in response.read().decode('utf-8')
    finally:server.shutdown();server.server_close();thread.join(5)
assert local_state.private_directory().is_dir()
print('Standalone public copy startup: PASS')
"""
            result=subprocess.run([sys.executable,'-c',code],cwd=share,env=environment,capture_output=True,text=True,encoding='utf-8',timeout=30)
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertIn('Standalone public copy startup: PASS',result.stdout)
