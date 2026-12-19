"""VK and Odnoklassniki: a page with no player data gets a sentence.

Measured 2026-12-12 from the server:
  * vk.com/video-… and m.vk.com both answer 200 with a 182 KB page that has no
    player state at all (no video_ext.php, no url720/url480, no mp4/m3u8) —
    VK serves video media to a signed-in session.
  * ok.ru/video/… answers a 740-byte stub; ok.ru/videoembed/<id> now returns
    HTML instead of JSON, so the old r.json() call raised and the resolver
    returned None, which the bot showed as "analysis failed".

Both now answer platform_needs_session, one shared locale key rendered with the
platform name.
"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import services.light_scrapers as ls


class _Resp:
    def __init__(self, status=200, text="", payload=None):
        self.status_code = status
        self.text = text
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Session:
    def __init__(self, resp):
        self.headers = {}
        self._resp = resp

    def get(self, url, headers=None, timeout=None, **kwargs):
        return self._resp


def test_vk_page_without_player_state_gets_a_verdict(monkeypatch):
    monkeypatch.setattr(ls, "_fetch_html_variants", lambda url, headers: ("<html>no player here</html>", url))
    monkeypatch.setattr(ls, "_session", lambda: _Session(_Resp(text="<html>no player</html>")))
    out = ls.resolve_vk("https://vk.com/video-124969741_456239393")
    assert out["error_reason"] == "platform_needs_session"
    assert out["platform"] == "VK"
    assert out["qualities"] == []


def test_ok_embed_html_without_options_gets_a_verdict(monkeypatch):
    # The embed is fetched with browser TLS impersonation now (ok.ru answers a
    # bare page to a python-requests fingerprint), so the transport under test
    # is _impersonate_get.
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=20, allow_redirects=True: _Resp(text="<html>no data-options</html>"))
    monkeypatch.setattr(ls, "_session", lambda: _Session(_Resp(text="<html>no data-options</html>")))
    out = ls.resolve_odnoklassniki("https://ok.ru/video/17365805309645")
    assert out["error_reason"] == "platform_needs_session"
    assert out["platform"] == "Odnoklassniki"


def test_ok_embed_reads_the_data_options_player_config(monkeypatch):
    options = (
        '{"videos":[{"name":"hd","url":"https://vd.okcdn.ru/hd.mp4"},'
        '{"name":"sd","url":"https://vd.okcdn.ru/sd.mp4"}]}'
    )
    page = '<div id="vp" data-options="' + options.replace('"', "&quot;") + '"></div>'
    monkeypatch.setattr(ls, "_impersonate_get", lambda url, headers=None, timeout=20, allow_redirects=True: _Resp(text=page))
    monkeypatch.setattr(ls, "_session", lambda: _Session(_Resp(text=page)))
    out = ls.resolve_odnoklassniki("https://ok.ru/video/17365805309645")
    assert out["media_type"] == "video"
    assert out["video_candidates"][0] == "https://vd.okcdn.ru/hd.mp4"
    assert [q["label"] for q in out["qualities"]] == ["720p", "480p"]


def test_shared_copy_names_the_platform():
    from handlers.download import _friendly_error
    from locales import TRANSLATIONS

    text = _friendly_error("ar", {"user_message_key": "platform_needs_session", "platform": "VK"})
    assert "VK" in text and text != "platform_needs_session"
    assert "{platform}" in TRANSLATIONS["en"]["platform_needs_session"]
