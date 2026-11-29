from utils.logger import redact_secrets


def test_telegram_bot_api_url_is_redacted():
    secret = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    message = f"HTTP Request: POST https://api.telegram.org/bot{secret}/getMe"
    safe = redact_secrets(message)
    assert secret not in safe
    assert "https://api.telegram.org/bot[REDACTED]/getMe" in safe


def test_standalone_bot_token_is_redacted():
    secret = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghi"
    safe = redact_secrets(f"configured BOT_TOKEN={secret}")
    assert secret not in safe
    assert "BOT_TOKEN=[REDACTED]" in safe
