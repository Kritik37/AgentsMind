import pytest

from agentsmind.redact import redact

CASES = [
    ("key sk-ant-api03-" + "x" * 40, "sk-ant-api03"),
    ("openai sk-proj-" + "A" * 30, "sk-proj-"),
    ("ghp_" + "a1" * 18, "ghp_"),
    ("AKIAIOSFODNN7EXAMPLE", "AKIAIOSFODNN7EXAMPLE"),
    ("vless://0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b@1.2.3.4:443?security=reality#x", "0f1e2d3c"),
    ('{"id": "0f1e2d3c-4b5a-6978-8a9b-0c1d2e3f4a5b", "flow": "xtls-rprx-vision"}', "0f1e2d3c"),
    ('"privateKey": "kL3x9_QmZ-abcdefghijklmnop"', "kL3x9_QmZ"),
    ("password=Hunter2xyz", "Hunter2xyz"),
    ("пароль: СуперСекрет123", "СуперСекрет123"),
    ("postgres://admin:s3cretPass@db.local:5432/app", "s3cretPass"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz012345", "abcdefghijklmnopqrstuvwxyz012345"),
    ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U", "eyJhbGci"),
    ("bot 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1", "AAHdqTcv"),
    ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXk\n-----END OPENSSH PRIVATE KEY-----", "b3BlbnNzaC1rZXk"),
    ("паспорт серия 40 12 номер 345678", "345678"),
    ("ИНН 7707083893", "7707083893"),
    ("СНИЛС 112-233-445 95", "112-233-445"),
    ("card 4111 1111 1111 1111 exp", "4111 1111"),
    ("Set-Cookie: sessionid=synth_cookie_val_999; Path=/; HttpOnly", "synth_cookie_val_999"),
    ("Cookie: session_key=synth_plain_cookie_555; theme=dark", "synth_plain_cookie_555"),
    ("Cookie: apptoken=fake_app_tok_777; _xsrf=fake_xsrf_888", "fake_app_tok_777"),
    ('{"Set-Cookie": "auth_sid=synth_json_cookie_123; Secure"}', "synth_json_cookie_123"),
    ("SHOP_CLIENT_ID=FakeShopClientId12345678", "FakeShopClientId12345678"),
    ('"clientId": "SyntheticClientId98765432"', "SyntheticClientId98765432"),
    ("security=reality&pbk=SynthRealityPubKey1234567890&sid=01a2b3c4ef", "SynthRealityPubKey1234567890"),
    ("security=reality&pbk=SynthRealityPubKey1234567890&sid=01a2b3c4ef", "01a2b3c4ef"),
    ('"publicKey": "SynthPublicKeyValueAbcdef1234"', "SynthPublicKeyValueAbcdef1234"),
    ('"sid": "a1b2c3d4e5f6"', "a1b2c3d4e5f6"),
    ('"shortIds": ["9f8e7d6c5b"]', "9f8e7d6c5b"),
    ("stripe sk_" + "live_" + "Synth0" * 4, "Synth0Synth0"),
    ("AWS_SECRET_ACCESS_KEY=SynthAwsSecret/1234567890", "SynthAwsSecret"),
    ("MINIO_ACCESS_KEY=SynthMinioKey123", "SynthMinioKey123"),
    ("export DJANGO_SECRET_KEY='SynthDjangoKey123'", "SynthDjangoKey123"),
    ('"secretKey": "SynthCamelKey123"', "SynthCamelKey123"),
    ("TS_AUTH_KEY: SynthAuthKey123", "SynthAuthKey123"),
    ("NPM_TOKEN_CI=SynthNpmToken123", "SynthNpmToken123"),
    ('"DB_PASSWORD_PROD": "SynthDbPass123"', "SynthDbPass123"),
    ("got ya29" + ".a0Synth_" + "Ab1-" * 8, "Ab1-Ab1"),
    ("got 1/" + "/0gSynth" + "Ab1-" * 8, "Ab1-Ab1"),
    ("got GOCSPX" + "-" + "Synth12" * 4, "Synth12"),
    ("got npm" + "_" + "Synth1" * 6, "Synth1"),
    ("got tvly" + "-dev-" + "Synth1" * 5, "Synth1"),
    ("İ got tvly" + "-" + "Synth1" * 5, "Synth1"),
    # length changes when lowercased, so the fallback patterns are used
    ("İ NPM_TOKEN_CI=SynthNpmToken123", "SynthNpmToken123"),
    ("İ MINIO_ACCESS_KEY=SynthMinioKey123", "SynthMinioKey123"),
]


@pytest.mark.parametrize("text,secret", CASES)
def test_masks(text, secret):
    out = redact(text)
    assert secret not in out
    assert "[REDACTED:" in out


@pytest.mark.parametrize("text", [
    "llama-server --port 8080 --embedding",
    "session 11111111-aaaa-4bbb-8ccc-000000000001 finished",
    "ошибка в строке 1234567890123 не номер карты",
    "Порог косинуса 0.35",
    "Authorization: Bearer ACCESS_TOKEN",
    "consider=true inside=false",
    "use cookie policy for session",
    "MAX_TOKEN_LIMIT=4096",
    "TOKEN_URL=https://auth.example.test/token",
    "SECRET_FILE_PATH=/run/secrets/app",
    "NPM_TOKEN_CI=${NPM_TOKEN}",
    "press the access key to continue",
    "npm_config_registry npm_lifecycle_event",
    "see https://example.test/1//0/page",
])
def test_keeps_ordinary_text(text):
    assert redact(text) == text
