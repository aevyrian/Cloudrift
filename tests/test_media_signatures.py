from unittest import TestCase
from urllib.parse import parse_qsl, urlsplit


class MediaSignatureTests(TestCase):
    def test_signature_issuer_only_allows_short_ttl(self):
        from app.media_signing import sign_media_params

        for ttl in (0, 601, 86_400, True):
            with self.subTest(ttl=ttl), self.assertRaises(ValueError):
                sign_media_params(bytes(32), 1, 'work-original', '123', now=100, ttl=ttl)
        exp, _ = sign_media_params(bytes(32), 1, 'work-original', '123', now=100, ttl=1)
        self.assertEqual(exp, 101)

    def test_compatible_url_binds_kind_index_epoch_and_expiry(self):
        from app.media_signing import build_signed_media_url, verify_media_signature

        seed = bytes(32)
        work = 'legacy-0123456789abcdef01234567'
        url = urlsplit(build_signed_media_url(seed, 1, 'work-compatible', work, 0, now=100))
        self.assertEqual(url.path, '/api/media/legacy-0123456789abcdef01234567/0')
        items = parse_qsl(url.query)
        query = dict(items)
        exp, sig = query['exp'], query['sig']
        self.assertEqual((exp, query['compatible']), ('700', 'true'))
        self.assertRegex(sig, r'^[A-Za-z0-9_-]{43}$')
        self.assertTrue(verify_media_signature(seed, 1, 'work-compatible', work, 0, exp, sig,
                                               now=699, query_items=items))
        for epoch, kind, resource, index, end, now in (
            (2, 'work-compatible', work, 0, exp, 699),
            (1, 'work-original', work, 0, exp, 699),
            (1, 'work-compatible', work, 1, exp, 699),
            (1, 'work-compatible', work + '/', 0, exp, 699),
            (1, 'work-compatible', work, '00', exp, 699),
            (1, 'work-compatible', work, 0, '0700', 699),
            (1, 'work-compatible', work, 0, exp, 700),
        ):
            self.assertFalse(verify_media_signature(seed, epoch, kind, resource, index, end, sig, now=now))

    def test_unexpected_duplicate_and_legacy_token_query_are_rejected(self):
        from app.media_signing import sign_media_params, validate_media_query_params, verify_media_signature

        seed = bytes(32)
        exp, sig = sign_media_params(seed, 2, 'work-original', '123', 1, now=100)
        params = [('exp', str(exp)), ('sig', sig)]
        self.assertTrue(validate_media_query_params(params))
        for extras in ([('token', '')], [('sig', sig)], [('exp', str(exp))],
                       [('extra', 'value')], [('compatible', 'true')]):
            self.assertFalse(verify_media_signature(seed, 2, 'work-original', '123', 1,
                                                    exp, sig, now=101, query_items=params + extras))
        self.assertFalse(validate_media_query_params(
            params + [('compatible', 'true'), ('compatible', 'true')], allow_compatible=True))

    def test_comment_asset_uses_existing_asset_url_and_zero_index(self):
        from app.media_signing import build_signed_media_url, verify_media_signature

        asset_id = 'f' * 32
        seed = bytes(32)
        url = urlsplit(build_signed_media_url(seed, 1, 'comment-asset', asset_id, 0, now=100))
        self.assertEqual(url.path, '/api/comment-assets/' + asset_id)
        query = dict(parse_qsl(url.query))
        self.assertTrue(verify_media_signature(seed, 1, 'comment-asset', asset_id, 0,
                                               query['exp'], query['sig'], now=101))
        self.assertFalse(verify_media_signature(seed, 1, 'comment-asset', asset_id, 1,
                                                query['exp'], query['sig'], now=101))
