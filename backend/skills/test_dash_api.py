import json
import time
from unittest.mock import patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from django.test import TestCase, override_settings

from skills.models import Member, PointsClaim

ISSUER = "https://auth.example.test/application/o/dash/"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeKeys:
    def get_signing_key_from_jwt(self, _token):
        return jwt.PyJWK.from_dict({**jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True), "alg": "RS256"})


def token(sub="person-1", aud="dash-client", iss=ISSUER, exp=300, key=KEY):
    now = int(time.time())
    return jwt.encode({"sub": sub, "aud": aud, "iss": iss, "iat": now, "exp": now + exp}, key, algorithm="RS256")


@override_settings(PERSON_TOKEN_ISSUERS=[ISSUER], PERSON_TOKEN_AUDIENCES=["dash-client"])
class EngagementTests(TestCase):
    def setUp(self):
        self.m = Member.objects.create(discord_id="1", authentik_sub="person-1", display_name="Me")
        patcher = patch("skills.person_token._keys_for", lambda _iss: FakeKeys())
        patcher.start()
        self.addCleanup(patcher.stop)

    def post(self, body, tok=None):
        return self.client.post(
            "/api/dash/v1/engagement/",
            data=json.dumps(body),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {tok or token()}",
        )

    def test_submits_a_pending_claim_for_the_person(self):
        r = self.post({"points": 5, "description": "Ran the open day stand"})
        self.assertEqual(r.status_code, 201)
        claim = PointsClaim.objects.get()
        self.assertEqual((claim.member, claim.status, str(claim.points)), (self.m, "pending", "5.00"))

    def test_rejects_bad_tokens(self):
        self.assertEqual(self.post({"points": 1, "description": "x"}, token(aud="other")).status_code, 401)
        self.assertEqual(self.post({"points": 1, "description": "x"}, token(iss="https://evil.test/")).status_code, 401)
        self.assertEqual(self.post({"points": 1, "description": "x"}, token(exp=-60)).status_code, 401)
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.assertEqual(self.post({"points": 1, "description": "x"}, token(key=other)).status_code, 401)
        r = self.client.post("/api/dash/v1/engagement/", data="{}", content_type="application/json")
        self.assertEqual(r.status_code, 401)
        self.assertFalse(PointsClaim.objects.exists())

    def test_bad_input_and_unknown_people(self):
        self.assertEqual(self.post({"points": -1, "description": "x"}).status_code, 400)
        self.assertEqual(self.post({"points": 1, "description": ""}).status_code, 400)
        with patch("skills.dash_api.sync_person_by_sub", return_value=None):
            self.assertEqual(self.post({"points": 1, "description": "x"}, token(sub="nobody")).status_code, 403)
        Member.objects.filter(pk=self.m.pk).update(archived_at="2026-01-01T00:00:00Z")
        self.assertEqual(self.post({"points": 1, "description": "x"}).status_code, 403)

    @override_settings(PERSON_TOKEN_ISSUERS=[], PERSON_TOKEN_AUDIENCES=[])
    def test_off_unless_configured(self):
        self.assertEqual(self.post({"points": 1, "description": "x"}).status_code, 503)
