import importlib
import io
import os
from unittest import mock

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from PIL import Image
from rest_framework.test import APIClient

from cms.models import CMSSection
from oghie import settings as settings_module
from products.models import Category, Product, ProductImage


class ServerlessConnectionPoolingTests(SimpleTestCase):
    """Guards against regressing to persistent DB connections on Vercel.

    Persistent connections (CONN_MAX_AGE > 0) held by short-lived serverless
    invocations exhausted Supabase's session-pooler connection cap and took
    down /api/products/ with "max clients reached in session mode".
    """

    def tearDown(self):
        importlib.reload(settings_module)

    def test_conn_max_age_is_zero_on_vercel(self):
        with mock.patch.dict(os.environ, {'VERCEL': '1', 'DATABASE_URL': 'sqlite:///test.db'}):
            importlib.reload(settings_module)
            self.assertEqual(settings_module.DATABASES['default']['CONN_MAX_AGE'], 0)

    def test_conn_max_age_is_nonzero_off_vercel(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('VERCEL', None)
            importlib.reload(settings_module)
            self.assertEqual(settings_module.DATABASES['default']['CONN_MAX_AGE'], 600)


class SupabasePoolerPortTests(SimpleTestCase):
    """Guards against silently regressing to Supabase's session pooler.

    Production intermittently 500'd across /api/products/, register, login,
    and the admin with "max clients reached in session mode" because
    DATABASE_URL pointed at Supabase's session pooler (port 5432, capped at
    15 concurrent clients) instead of the transaction pooler (port 6543).
    """

    def tearDown(self):
        importlib.reload(settings_module)

    def test_supabase_session_pooler_port_is_rewritten_to_transaction_pooler(self):
        url = 'postgres://user:pass@aws-1-ap-southeast-2.pooler.supabase.com:5432/postgres'
        with mock.patch.dict(os.environ, {'DATABASE_URL': url}):
            importlib.reload(settings_module)
            self.assertEqual(settings_module.DATABASES['default']['PORT'], 6543)

    def test_transaction_pooler_port_is_left_alone(self):
        url = 'postgres://user:pass@aws-1-ap-southeast-2.pooler.supabase.com:6543/postgres'
        with mock.patch.dict(os.environ, {'DATABASE_URL': url}):
            importlib.reload(settings_module)
            self.assertEqual(settings_module.DATABASES['default']['PORT'], 6543)

    def test_non_supabase_postgres_host_on_5432_is_left_alone(self):
        url = 'postgres://user:pass@localhost:5432/postgres'
        with mock.patch.dict(os.environ, {'DATABASE_URL': url}):
            importlib.reload(settings_module)
            self.assertEqual(settings_module.DATABASES['default']['PORT'], 5432)


R2_ENV = {
    'R2_ACCOUNT_ID': 'account', 'R2_BUCKET': 'photos', 'R2_ACCESS_KEY_ID': 'key',
    'R2_SECRET_ACCESS_KEY': 'secret', 'R2_PUBLIC_URL': 'https://media.example.com/',
}


class PhotoStorageSettingsTests(SimpleTestCase):
    def tearDown(self):
        importlib.reload(settings_module)

    def _settings(self, **env):
        with mock.patch.dict(os.environ, env):
            os.environ['DATABASE_URL'] = 'postgres://u:p@h/db'
            for name in {*R2_ENV, 'VERCEL'} - env.keys():
                os.environ.pop(name, None)
            return importlib.reload(settings_module)

    def test_all_settings_turn_r2_on(self):
        settings = self._settings(VERCEL='1', **R2_ENV)
        options = settings.STORAGES['default']['OPTIONS']
        self.assertEqual(options['endpoint_url'], 'https://account.r2.cloudflarestorage.com')
        self.assertEqual(options['custom_domain'], 'media.example.com')
        self.assertTrue(settings.UPLOADS_ENABLED)

    def test_a_missing_setting_turns_uploads_off_on_vercel_only(self):
        incomplete = {k: v for k, v in R2_ENV.items() if k != 'R2_SECRET_ACCESS_KEY'}
        with self.assertLogs(settings_module.__name__, 'WARNING') as log:
            settings = self._settings(VERCEL='1', **incomplete)
        self.assertIn('R2_SECRET_ACCESS_KEY', log.output[0])
        self.assertFalse(settings.UPLOADS_ENABLED)
        self.assertIn('FileSystemStorage', settings.STORAGES['default']['BACKEND'])
        self.assertTrue(self._settings().UPLOADS_ENABLED)

    def test_static_files_keep_their_storage(self):
        for env in ({}, R2_ENV):
            self.assertIn('whitenoise', self._settings(**env).STORAGES['staticfiles']['BACKEND'])


class UploadsOffTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(User.objects.create_superuser('boss', password='x'))
        self.category = Category.objects.create(name='Belts', slug='belts')
        self.product = Product.objects.create(name='Belt', slug='belt', category=self.category, price=1)

    def _photo(self):
        data = io.BytesIO()
        Image.new('RGB', (2, 2)).save(data, 'PNG')
        return SimpleUploadedFile('a.png', data.getvalue(), 'image/png')

    @override_settings(UPLOADS_ENABLED=False)
    def test_uploads_are_refused_with_a_message(self):
        for url, data in (
            ('/api/products/images/', {'product': self.product.pk, 'image': self._photo()}),
            ('/api/cms/sections/', {'title': 'A', 'slug': 'a', 'image': self._photo()}),
        ):
            response = self.client.post(url, data, format='multipart')
            self.assertEqual(response.status_code, 400, response.content)
            self.assertIn('not set up', str(response.json()['image']))

    @override_settings(UPLOADS_ENABLED=False)
    def test_a_linked_photo_can_still_be_saved(self):
        ProductImage(product=self.product, image='https://example.com/a').full_clean()
        CMSSection(title='A', slug='a', body='b', image='https://example.com/a').full_clean()


class SigningKeyTests(SimpleTestCase):
    """A deployment must not use the key meant for local work."""

    def tearDown(self):
        importlib.reload(settings_module)

    def _key(self, **env):
        with mock.patch.dict(os.environ, {'DATABASE_URL': 'postgres://u:p@h/db', **env}):
            os.environ.pop('SECRET_KEY', None) if 'SECRET_KEY' not in env else None
            return importlib.reload(settings_module).SECRET_KEY

    def test_deployment_does_not_use_the_local_key(self):
        self.assertNotIn('insecure', self._key(VERCEL='1'))

    def test_own_key_wins(self):
        self.assertEqual(self._key(VERCEL='1', SECRET_KEY='mine'), 'mine')
