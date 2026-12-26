"""Regression tests for the dashboard link, the rebuilt admin blueprint and security hardening."""
import pytest

from app.extensions import db
from app.models import AdminLog, Subscriber
from app.utils import is_public_url, safe_next_url
from tests.conftest import login


# ------------------------------------------------------------- dashboard link
def test_public_site_links_to_dashboard(client):
    html = client.get("/").get_data(as_text=True)
    assert 'href="/admin/"' in html and "Editorial login" in html  # visible to visitors, leads to the login


def test_logged_in_staff_see_dashboard_link_in_topbar(admin_client):
    html = admin_client.get("/").get_data(as_text=True)
    assert 'class="dash-link"' in html


def test_dashboard_link_leads_to_login_when_signed_out(client):
    r = client.get("/admin/")
    assert r.status_code == 302 and "/admin/login" in r.headers["Location"]


# --------------------------------------------------------------- smoke test
@pytest.mark.parametrize("path", ["/admin/", "/admin/articles", "/admin/articles?status=draft&kind=news&q=x",
                                  "/admin/articles/new", "/admin/collected", "/admin/collected?status=rejected",
                                  "/admin/categories", "/admin/authors", "/admin/ticker", "/admin/subscribers",
                                  "/admin/subscribers?q=a", "/admin/logs"])
def test_every_admin_page_renders(admin_client, path):
    assert admin_client.get(path).status_code == 200


def test_edit_and_preview_render(admin_client, make_article):
    a = make_article("Preview me", status="draft")
    assert admin_client.get(f"/admin/articles/{a.id}/edit").status_code == 200
    r = admin_client.get(f"/admin/articles/{a.id}/preview")
    assert r.status_code == 200 and b"noindex" in r.data


# ------------------------------------------------------------ open redirects
@pytest.mark.parametrize("target", ["/\\evil.example", "/\\/evil.example", "//evil.example", "https://evil.example",
                                    "javascript:alert(1)", "/ok\r\nX: y", ""])
def test_safe_next_url_rejects_unsafe_targets(target):
    assert safe_next_url(target) is None


def test_safe_next_url_allows_local_paths():
    assert safe_next_url("/article/some-slug?x=1") == "/article/some-slug?x=1"


def test_login_next_backslash_trick_is_blocked(client):
    r = client.post("/admin/login?next=/\\evil.example", data={"email": "admin@example.com",
                                                              "password": "correct-horse-battery"})
    assert r.status_code == 302 and "evil.example" not in r.headers["Location"]


# --------------------------------------------------------------- login abuse
def test_account_lockout_after_repeated_failures(client, app):
    for _ in range(10):
        assert client.post("/admin/login", data={"email": "admin@example.com", "password": "nope"}).status_code == 401
    # even the right password is refused while locked, and unknown e-mails behave identically
    assert login(client).status_code == 429
    assert client.post("/admin/login", data={"email": "ghost@example.com", "password": "x"}).status_code == 401


def test_inactive_user_cannot_sign_in(client, app):
    from app.models import User
    with app.app_context():
        User.query.filter_by(email="editor@example.com").first().is_active_user = False
        db.session.commit()
    assert login(client, "editor@example.com", "another-long-password").status_code == 401


# --------------------------------------------------------------------- SSRF
@pytest.mark.parametrize("url", ["http://127.0.0.1/rss", "http://localhost:5000/x", "http://169.254.169.254/latest/meta-data",
                                 "http://10.0.0.5/feed", "http://[::1]/feed", "file:///etc/passwd", "ftp://example.com/x",
                                 "http://[::ffff:127.0.0.1]/x"])
def test_is_public_url_blocks_internal_targets(url):
    assert is_public_url(url) is False


def test_admin_cannot_add_internal_feed(admin_client, app):
    from app.models import Source
    admin_client.post("/admin/sources/add", data={"name": "Evil", "feed_url": "http://169.254.169.254/latest/meta-data"})
    with app.app_context():
        assert Source.query.filter_by(name="Evil").count() == 0


def test_collector_refuses_internal_urls(app):
    from app.services import collector, feeds
    with app.test_request_context():
        with pytest.raises(feeds.FeedError):
            collector._http_get("http://127.0.0.1:8080/secret")


# ----------------------------------------------------- CSV / uploads / roles
def test_subscriber_csv_neutralises_formulas(admin_client, app):
    with app.app_context():
        db.session.add(Subscriber(email="=cmd|calc@evil.example"))
        db.session.commit()
    body = admin_client.get("/admin/subscribers/export.csv").get_data(as_text=True)
    assert "'=cmd" in body and "\n=cmd" not in body


def test_uploads_route_only_serves_generated_names(client):
    for name in ("../config.py", "..%2fconfig.py", "shell.php", "x.jpg", "a" * 20 + ".png"):
        assert client.get(f"/uploads/{name}").status_code == 404


def test_editor_blocked_from_admin_only_routes(client):
    login(client, "editor@example.com", "another-long-password")
    for path in ("/admin/categories", "/admin/authors", "/admin/subscribers", "/admin/subscribers/export.csv", "/admin/logs"):
        assert client.get(path).status_code == 403, path
    for path in ("/admin/sources/add", "/admin/sources/1/toggle", "/admin/subscribers/1/delete"):
        assert client.post(path).status_code == 403, path


def test_category_with_articles_cannot_be_deleted(admin_client, app, make_article):
    from app.models import Category
    a = make_article("Keep me")
    r = admin_client.post(f"/admin/categories/{a.category_id}/delete")
    assert r.status_code == 302
    with app.app_context():
        assert db.session.get(Category, a.category_id) is not None


def test_login_events_are_audited(client, app):
    login(client)
    with app.app_context():
        assert AdminLog.query.filter_by(action="login").count() == 1


# ---------------------------------------------------- scheduled (future date) articles
def test_future_publication_time_is_flagged_not_silent(admin_client, app):
    from datetime import timedelta
    from app.models import Article, Category, utcnow
    cid = Category.query.filter_by(slug="world").first().id if False else None
    with app.app_context():
        cid = Category.query.filter_by(slug="world").first().id
    when = (utcnow() + timedelta(hours=5, minutes=30) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
    admin_client.post("/admin/articles/new", data=dict(title="Typed IST time", summary="s", kind="news", body="<p>x</p>",
                      category_id=cid, author_id="1", action="publish", published_at=when))
    page = admin_client.get("/admin/articles").get_data(as_text=True)
    assert "scheduled" in page                       # list says so
    assert admin_client.get("/article/typed-ist-time").status_code == 404   # and it really is hidden
    with app.app_context():
        assert Article.query.one().is_scheduled


def test_dashboard_date_is_entered_in_ist_and_stored_as_utc(admin_client, app):
    from datetime import timedelta
    from app.models import Article, Category, utcnow
    with app.app_context():
        cid = Category.query.filter_by(slug="world").first().id
    typed_ist = (utcnow() + timedelta(hours=5, minutes=30) - timedelta(minutes=10)).replace(microsecond=0)  # 10 min ago in IST
    admin_client.post("/admin/articles/new", data=dict(title="Typed IST now", summary="s", kind="news", body="<p>x</p>",
                      category_id=cid, author_id="1", action="publish", published_at=typed_ist.strftime("%Y-%m-%dT%H:%M")))
    assert admin_client.get("/article/typed-ist-now").status_code == 200       # live immediately, not hidden for 5h30m
    with app.app_context():
        stored = Article.query.filter_by(slug="typed-ist-now").one().published_at
        assert abs((stored - (utcnow() - timedelta(minutes=10))).total_seconds()) < 120   # stored as UTC
    edit = admin_client.get("/admin/articles/1/edit").get_data(as_text=True)
    assert typed_ist.strftime("%Y-%m-%dT%H:%M") in edit                         # form shows IST again
