import unittest
import socket
import threading
import time
import json
import os
import shutil
import tempfile
import sys
import io
import importlib.util

# Load server.py directly by file path
server_dir = os.path.dirname(os.path.abspath(__file__))
server_path = os.path.join(server_dir, 'server.py')
spec = importlib.util.spec_from_file_location("veilchat_server", server_path)
srv = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv)

media_path = os.path.join(server_dir, 'media_server.py')
mspec = importlib.util.spec_from_file_location("veilchat_media_server", media_path)
media_srv = importlib.util.module_from_spec(mspec)
mspec.loader.exec_module(media_srv)


class BackendUnitTests(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.orig_users = srv.USERS_FILE
        self.orig_offline = srv.OFFLINE_FILE
        self.orig_groups = srv.GROUPS_FILE
        self.orig_profiles = srv.PROFILES_FILE
        self.orig_upload_folder = media_srv.UPLOAD_FOLDER

        srv.USERS_FILE = os.path.join(self.test_dir, 'users.json')
        srv.OFFLINE_FILE = os.path.join(self.test_dir, 'offline.json')
        srv.GROUPS_FILE = os.path.join(self.test_dir, 'groups.json')
        srv.PROFILES_FILE = os.path.join(self.test_dir, 'profiles.json')

        self.media_upload_dir = os.path.join(self.test_dir, 'media_uploads')
        os.makedirs(self.media_upload_dir, exist_ok=True)
        media_srv.UPLOAD_FOLDER = self.media_upload_dir

    def tearDown(self):
        srv.USERS_FILE = self.orig_users
        srv.OFFLINE_FILE = self.orig_offline
        srv.GROUPS_FILE = self.orig_groups
        srv.PROFILES_FILE = self.orig_profiles
        media_srv.UPLOAD_FOLDER = self.orig_upload_folder
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_save_and_verify_user(self):
        ok, msg = srv.save_user("testuser", "securepass123")
        self.assertTrue(ok, f"User registration failed: {msg}")

        # Verify valid credentials
        self.assertTrue(srv.verify_user("testuser", "securepass123"))
        # Verify invalid credentials
        self.assertFalse(srv.verify_user("testuser", "wrongpass"))
        # Verify non-existent user
        self.assertFalse(srv.verify_user("nouser", "securepass123"))
        # Verify duplicate registration rejection
        dup_ok, dup_msg = srv.save_user("testuser", "otherpass")
        self.assertFalse(dup_ok)
        self.assertIn("already taken", dup_msg)

    def test_offline_queue_and_delivery(self):
        msg_payload = {"to_user": "bob", "content": "hello bob", "sender": "alice"}
        srv.queue_offline("bob", "TEXT", msg_payload)

        offline_data = srv.load_json(srv.OFFLINE_FILE)
        self.assertIn("bob", offline_data)
        self.assertEqual(len(offline_data["bob"]), 1)
        self.assertEqual(offline_data["bob"][0]["sender"], "alice")

    def test_group_creation(self):
        grp = srv.create_group("grp_123", "Test Group", "alice", ["alice", "bob"])
        self.assertEqual(grp["id"], "grp_123")
        self.assertEqual(grp["name"], "Test Group")
        self.assertEqual(grp["owner"], "alice")
        self.assertIn("bob", grp["members"])

        fetched = srv.get_group("grp_123")
        self.assertEqual(fetched["id"], "grp_123")

    def test_media_server_health(self):
        with media_srv.app.test_client() as client:
            res = client.get('/health')
            self.assertEqual(res.status_code, 200)
            data = res.get_json()
            self.assertEqual(data.get('status'), 'ok')

    def test_media_upload_and_download_roundtrip(self):
        with media_srv.app.test_client() as client:
            payload = b"encrypted_binary_payload_0123456789"
            data = {
                'file': (io.BytesIO(payload), 'test_sample.enc')
            }
            res = client.post('/upload', data=data, content_type='multipart/form-data')
            self.assertEqual(res.status_code, 200)
            json_res = res.get_json()
            self.assertIn('filename', json_res)
            filename = json_res['filename']

            # Download and verify bytes
            dl_res = client.get(f'/download/{filename}')
            self.assertEqual(dl_res.status_code, 200)
            self.assertEqual(dl_res.data, payload)
            dl_res.close()

    def test_media_dangerous_extension_rejected(self):
        with media_srv.app.test_client() as client:
            payload = b"malicious executable or script"
            data = {
                'file': (io.BytesIO(payload), 'exploit.exe')
            }
            res = client.post('/upload', data=data, content_type='multipart/form-data')
            self.assertEqual(res.status_code, 400)
            json_res = res.get_json()
            self.assertIn('not permitted', json_res.get('error', ''))

    def test_media_path_traversal_blocked(self):
        with media_srv.app.test_client() as client:
            res = client.get('/download/../../etc/passwd')
            # Should be 404 or 400, never leak system files
            self.assertIn(res.status_code, (400, 404))

    def test_concurrent_user_registrations(self):
        # Verify thread safety of atomic JSON persistence under concurrent registration
        results = []

        def worker(idx):
            ok, _ = srv.save_user(f"concurrent_user_{idx}", f"pass_{idx}")
            results.append(ok)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(results), 10)
        self.assertTrue(all(results))
        users = srv.load_json(srv.USERS_FILE)
        for i in range(10):
            self.assertIn(f"concurrent_user_{i}", users)


    def test_media_upload_missing_file_part_rejected(self):
        with media_srv.app.test_client() as client:
            res = client.post('/upload', data={}, content_type='multipart/form-data')
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.get_json().get('error'), 'No file uploaded')

    def test_media_upload_empty_filename_rejected(self):
        with media_srv.app.test_client() as client:
            data = {'file': (io.BytesIO(b'encrypted-bytes'), '')}
            res = client.post('/upload', data=data, content_type='multipart/form-data')
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.get_json().get('error'), 'No filename provided')

    def test_media_upload_disallowed_extension_case_variations_rejected(self):
        filenames = (
            'payload.EXE',
            'payload.Py',
            'payload.SH',
            'payload.enc.exe',
            'payload.tar.gz',
        )
        with media_srv.app.test_client() as client:
            for filename in filenames:
                with self.subTest(filename=filename):
                    data = {'file': (io.BytesIO(b'not-media'), filename)}
                    res = client.post(
                        '/upload', data=data, content_type='multipart/form-data'
                    )
                    self.assertEqual(res.status_code, 400)
                    self.assertIn('not permitted', res.get_json().get('error', ''))
        upload_folder = media_srv.UPLOAD_FOLDER
        stored = os.listdir(upload_folder) if os.path.isdir(upload_folder) else []
        self.assertEqual(stored, [])

    def test_media_upload_allowed_extension_case_insensitive(self):
        payload = b'encrypted-photo-bytes'
        with media_srv.app.test_client() as client:
            data = {'file': (io.BytesIO(payload), 'photo.ENC')}
            res = client.post('/upload', data=data, content_type='multipart/form-data')
            self.assertEqual(res.status_code, 200)
            filename = res.get_json()['filename']
            self.assertTrue(filename.endswith('.enc'))
            dl_res = client.get(f'/download/{filename}')
            self.assertEqual(dl_res.status_code, 200)
            self.assertEqual(dl_res.data, payload)
            dl_res.close()

    def test_media_upload_traversal_filename_stays_in_upload_folder(self):
        payload = b'encrypted-bytes'
        with media_srv.app.test_client() as client:
            data = {'file': (io.BytesIO(payload), '../../evil.enc')}
            res = client.post('/upload', data=data, content_type='multipart/form-data')
            self.assertEqual(res.status_code, 200)
            filename = res.get_json()['filename']
        self.assertTrue(filename.endswith('.enc'))
        self.assertEqual(filename, os.path.basename(filename))
        self.assertNotIn('/', filename)
        self.assertNotIn('\\', filename)
        self.assertTrue(os.path.isfile(os.path.join(media_srv.UPLOAD_FOLDER, filename)))
        self.assertFalse(os.path.exists(os.path.join(self.test_dir, 'evil.enc')))

    def test_media_download_nonexistent_file_returns_404_json(self):
        with media_srv.app.test_client() as client:
            res = client.get('/download/does-not-exist.enc')
            self.assertEqual(res.status_code, 404)
            self.assertEqual(res.get_json().get('error'), 'File not found')

    def test_media_download_encoded_traversal_variants_blocked(self):
        paths = (
            '/download/..%2F..%2Fetc%2Fpasswd',
            '/download/%2e%2e%2f%2e%2e%2fetc%2fpasswd',
            '/download/..%5C..%5Cetc%5Cpasswd',
            '/download/%2e%2e%5csecret.enc',
            '/download/%2Fetc%2Fpasswd',
        )
        with media_srv.app.test_client() as client:
            for path in paths:
                with self.subTest(path=path):
                    res = client.get(path)
                    self.assertIn(res.status_code, (400, 404))
                    self.assertNotIn(b'root:', res.data)

    def test_media_download_symlink_escape_blocked(self):
        secret_path = os.path.join(self.test_dir, 'secret.enc')
        with open(secret_path, 'wb') as secret_file:
            secret_file.write(b'top-secret-bytes')
        os.makedirs(media_srv.UPLOAD_FOLDER, exist_ok=True)
        link_path = os.path.join(media_srv.UPLOAD_FOLDER, 'link.enc')
        try:
            os.symlink(secret_path, link_path)
        except (OSError, NotImplementedError):
            self.skipTest('symlinks are not available in this environment')
        with media_srv.app.test_client() as client:
            res = client.get('/download/link.enc')
            self.assertEqual(res.status_code, 403)
            self.assertEqual(res.get_json().get('error'), 'Access denied')
            self.assertNotIn(b'top-secret-bytes', res.data)

    def test_media_download_directory_returns_404(self):
        os.makedirs(os.path.join(media_srv.UPLOAD_FOLDER, 'folder.enc'))
        with media_srv.app.test_client() as client:
            res = client.get('/download/folder.enc')
            self.assertEqual(res.status_code, 404)

    def test_media_upload_oversized_file_returns_413_json(self):
        original_limit = media_srv.app.config.get('MAX_CONTENT_LENGTH')
        media_srv.app.config['MAX_CONTENT_LENGTH'] = 1024
        try:
            with media_srv.app.test_client() as client:
                data = {'file': (io.BytesIO(b'x' * 4096), 'large.enc')}
                res = client.post(
                    '/upload', data=data, content_type='multipart/form-data'
                )
                self.assertEqual(res.status_code, 413)
                self.assertIn('too large', res.get_json().get('error', ''))
        finally:
            media_srv.app.config['MAX_CONTENT_LENGTH'] = original_limit
        upload_folder = media_srv.UPLOAD_FOLDER
        stored = os.listdir(upload_folder) if os.path.isdir(upload_folder) else []
        self.assertEqual(stored, [])

    def test_media_upload_creates_missing_upload_folder(self):
        nested_folder = os.path.join(self.test_dir, 'nested', 'media', 'uploads')
        media_srv.UPLOAD_FOLDER = nested_folder
        self.assertFalse(os.path.exists(nested_folder))
        payload = b'encrypted-bytes'
        with media_srv.app.test_client() as client:
            data = {'file': (io.BytesIO(payload), 'note.enc')}
            res = client.post('/upload', data=data, content_type='multipart/form-data')
            self.assertEqual(res.status_code, 200)
            filename = res.get_json()['filename']
            self.assertTrue(os.path.isdir(nested_folder))
            self.assertTrue(os.path.isfile(os.path.join(nested_folder, filename)))
            dl_res = client.get(f'/download/{filename}')
            self.assertEqual(dl_res.status_code, 200)
            self.assertEqual(dl_res.data, payload)
            dl_res.close()

    def test_media_upload_extensionless_file_defaults_to_enc(self):
        payload = b'encrypted-bytes'
        with media_srv.app.test_client() as client:
            data = {'file': (io.BytesIO(payload), 'attachment')}
            res = client.post('/upload', data=data, content_type='multipart/form-data')
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.get_json()['filename'].endswith('.enc'))
            self.assertEqual(res.get_json()['size'], len(payload))


if __name__ == '__main__':
    unittest.main()
