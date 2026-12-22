from corsheaders.middleware import CorsMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from config.settings.cors import CORS_ALLOWED_ORIGIN_REGEXES


@override_settings(
    CORS_ALLOWED_ORIGIN_REGEXES=CORS_ALLOWED_ORIGIN_REGEXES,
    CORS_ALLOWED_ORIGINS=[],
    CORS_ALLOW_ALL_ORIGINS=False,
)
class WorkerOriginTests(SimpleTestCase):
    def test_browser_origins(self):
        middleware = CorsMiddleware(lambda request: HttpResponse())
        for origin, expected in [
            ('https://aqua.network', True),
            ('https://aquarius-frontend-preview.gleb1581.workers.dev', True),
            ('https://15851ec2-aquarius-frontend-preview.gleb1581.workers.dev', True),
            ('https://pr-337-aquarius-frontend-preview.gleb1581.workers.dev', True),
            ('https://feature-ui-aquarius-frontend-preview.gleb1581.workers.dev', True),
            ('https://aquarius-frontend-staging.gleb1581.workers.dev', True),
            ('https://aquarius-frontend-testnet.gleb1581.workers.dev', True),
            ('https://other.gleb1581.workers.dev', False),
            ('https://aquarius-frontend-preview.other.workers.dev', False),
            ('https://aquarius-frontend-preview.gleb1581.workers.dev.example.org', False),
            ('http://aquarius-frontend-preview.gleb1581.workers.dev', False),
        ]:
            with self.subTest(origin=origin):
                response = middleware(RequestFactory().get('/', HTTP_ORIGIN=origin))
                self.assertEqual(
                    response.get('Access-Control-Allow-Origin'), origin if expected else None,
                )
