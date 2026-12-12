from fastapi.testclient import TestClient

from app.main import app


def test_home_screen_icons_load_without_sign_in():
    # iOS fetches the icon when "Add to Home Screen" is tapped, from the
    # sign-in page too, so it must not be behind sign-in.
    anon = TestClient(app)
    for name in ("app-180", "app-32", "card-180", "card-32"):
        r = anon.get(f"/icons/{name}.png")
        assert r.status_code == 200, name
        assert r.headers["content-type"] == "image/png"
        assert r.content[:8] == b"\x89PNG\r\n\x1a\n"


def test_pages_point_at_their_icon():
    anon = TestClient(app)
    assert '/icons/app-180.png' in anon.get("/signin.html").text
    assert '/icons/card-180.png' in anon.get("/card.html").text
