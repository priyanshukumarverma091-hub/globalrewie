"""Editorial dashboard: sign-in, articles, review queue, categories, authors,
ticker, subscribers and the activity log.

Security model
--------------
* Default-deny: a ``before_request`` gate requires a signed-in user for every
  route in this blueprint except ``login``. New routes are protected
  automatically; admin-only routes add ``@admin_required`` on top.
* Every state change is a POST (CSRF-protected by Flask-WTF in the app factory).
* Article HTML is passed through the allow-list sanitiser before it is stored.
* Login: per-IP rate limit, per-account lock-out (shared across workers via the
  activity log), generic error messages and equalised timing.
"""
import csv
import io
from datetime import timedelta
from functools import wraps

from flask import (Blueprint, Response, abort, current_app, flash, redirect,
                   render_template, request, session, url_for)
from flask_login import current_user, login_user, logout_user
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from werkzeug.security import check_password_hash, generate_password_hash

from ..extensions import db, limiter, login_manager
from ..models import (AdminLog, Article, Author, Category, Source, Subscriber,
                      TickerItem, User, utcnow)
from ..services import collector
from ..textutil import escape_like, sanitize_html, strip_tags
from ..utils import (UploadError, delete_image, is_http_url, is_public_url, log_action,
                     parse_local_datetime, safe_next_url, save_image, to_int, unique_slug,
                     utc_to_editor, editor_to_utc)

bp = Blueprint("admin", __name__)

# Hash of a throw-away password: checked when the e-mail is unknown so that
# "no such user" and "wrong password" take the same time.
_DUMMY_HASH = generate_password_hash("timing-equaliser-not-a-real-password")
LOCKOUT_AFTER = 10                      # failed attempts ...
LOCKOUT_WINDOW = timedelta(minutes=15)  # ... within this window lock the account
PER_PAGE_LOGS = 50


# ------------------------------------------------------------------ guards
@bp.before_request
def require_login():
    if request.endpoint == "admin.login":
        return None
    if not current_user.is_authenticated:
        return login_manager.unauthorized()
    return None


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not current_user.is_admin:
            abort(403)
        return view(*args, **kwargs)
    return wrapper


def _page() -> int:
    return max(1, request.args.get("page", 1, type=int) or 1)


def _back(default_endpoint: str, **kw):
    return redirect(url_for(default_endpoint, **kw))


# -------------------------------------------------------------------- auth
def _locked_out(email: str) -> bool:
    since = utcnow() - LOCKOUT_WINDOW
    failures = AdminLog.query.filter(AdminLog.action == "login_failed", AdminLog.target == email,
                                     AdminLog.created_at >= since).count()
    return failures >= LOCKOUT_AFTER


@bp.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute; 30 per hour", methods=["POST"],
               deduct_when=lambda resp: resp.status_code in (401, 429))
def login():
    if current_user.is_authenticated:
        return redirect(url_for("admin.dashboard"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()[:254]
        password = request.form.get("password", "")[:1024]
        if _locked_out(email):
            flash("Too many failed attempts. Please wait 15 minutes and try again.", "error")
            return render_template("admin/login.html"), 429
        user = User.query.filter_by(email=email).first()
        password_ok = check_password_hash(user.password_hash if user else _DUMMY_HASH, password)
        if user and password_ok and user.is_active:
            session.clear()  # never keep pre-login session data
            login_user(user, remember=False)
            session.permanent = True
            user.last_login_at = utcnow()
            log_action("login", target=user.email, user_id=user.id)
            db.session.commit()
            return redirect(safe_next_url(request.args.get("next")) or url_for("admin.dashboard"))
        log_action("login_failed", target=email, user_id=user.id if user else None)
        db.session.commit()
        flash("Incorrect email or password.", "error")
        return render_template("admin/login.html"), 401
    return render_template("admin/login.html")


@bp.route("/logout", methods=["POST"])
def logout():
    log_action("logout", target=current_user.email)
    db.session.commit()
    logout_user()
    session.clear()
    flash("You have been signed out.", "success")
    return redirect(url_for("admin.login"))


# --------------------------------------------------------------- dashboard
@bp.route("/")
def dashboard():
    editorial = Article.query.filter(Article.kind != "collected")
    stats = {
        "total": editorial.count(),
        "published": editorial.filter(Article.status == "published").count(),
        "draft": editorial.filter(Article.status == "draft").count(),
        "pending": Article.query.filter_by(kind="collected", status="pending").count(),
        "subscribers": Subscriber.query.filter_by(is_active=True).count(),
        "views": db.session.query(func.coalesce(func.sum(Article.views), 0)).scalar() or 0,
    }
    recent = editorial.order_by(Article.updated_at.desc()).limit(8).all()
    logs = AdminLog.query.order_by(AdminLog.created_at.desc()).limit(8).all() if current_user.is_admin else []
    return render_template("admin/dashboard.html", stats=stats, recent=recent, logs=logs, title="Dashboard")


# ---------------------------------------------------------------- articles
@bp.route("/articles")
def articles():
    term = request.args.get("q", "").strip()[:100]
    status = request.args.get("status", "")
    kind = request.args.get("kind", "")
    cat = to_int(request.args.get("category"))
    q = Article.query.filter(Article.kind != "collected")
    if term:
        q = q.filter(Article.title.ilike(f"%{escape_like(term)}%", escape="\\"))
    if status in Article.STATUSES:
        q = q.filter(Article.status == status)
    else:
        status = ""
    if kind in Article.EDITORIAL_KINDS:
        q = q.filter(Article.kind == kind)
    else:
        kind = ""
    if cat:
        q = q.filter(Article.category_id == cat)
    pg = q.order_by(Article.updated_at.desc()).paginate(page=_page(), per_page=current_app.config["ADMIN_PER_PAGE"],
                                                       error_out=False)
    categories = Category.query.order_by(Category.sort_order, Category.name).all()
    return render_template("admin/articles.html", pg=pg, term=term, status=status, kind=kind, cat=cat,
                           categories=categories, title="Articles")


def _dt_input(value) -> str:
    return utc_to_editor(value).strftime("%Y-%m-%dT%H:%M") if value else ""


def _values_from_article(a: Article) -> dict:
    return {
        "title": a.title or "", "subtitle": a.subtitle or "", "summary": a.summary or "",
        "body": sanitize_html(a.body or ""), "kind": a.kind or "news", "category_id": a.category_id,
        "author_id": a.author_id, "analysis_type": a.analysis_type or "", "country": a.country or "",
        "timeline": a.timeline or "", "commentary": a.commentary or "", "references": a.references or "",
        "tags": a.tags or "", "meta_description": a.meta_description or "", "slug": a.slug or "",
        "published_at": _dt_input(a.published_at), "is_featured": bool(a.is_featured),
        "is_editors_pick": bool(a.is_editors_pick), "featured_image": a.featured_image or "",
        "image_alt": a.image_alt or "", "image_credit": a.image_credit or "",
        "source_name": a.source_name or "", "source_url": a.source_url or "",
    }


def _values_from_form(a: Article) -> dict:
    """Read the posted form. A field that is absent from the form (e.g. the body
    of an aggregated headline) keeps the article's existing value."""
    current = _values_from_article(a)
    form = request.form

    def text(name, limit):
        return form.get(name, current[name] if isinstance(current[name], str) else "").strip()[:limit] \
            if name in form else current[name]

    def block(name, limit=20000):
        return form.get(name, "").replace("\r\n", "\n").strip()[:limit] if name in form else current[name]

    v = dict(current)
    v["title"] = text("title", 300)
    v["subtitle"] = text("subtitle", 400)
    v["summary"] = text("summary", 1000)
    v["body"] = sanitize_html(form.get("body", "")[:500_000]) if "body" in form else current["body"]
    v["kind"] = form.get("kind", current["kind"]) if a.kind != "collected" else "collected"
    v["category_id"] = to_int(form.get("category_id")) if "category_id" in form else current["category_id"]
    v["author_id"] = to_int(form.get("author_id")) if "author_id" in form else current["author_id"]
    v["analysis_type"] = text("analysis_type", 40)
    v["country"] = text("country", 80)
    v["timeline"] = block("timeline")
    v["commentary"] = block("commentary")
    v["references"] = block("references")
    v["tags"] = text("tags", 500)
    v["meta_description"] = text("meta_description", 300)
    v["slug"] = text("slug", 120)
    v["published_at"] = text("published_at", 25)
    v["is_featured"] = "is_featured" in form
    v["is_editors_pick"] = "is_editors_pick" in form
    v["image_alt"] = text("image_alt", 250)
    v["image_credit"] = text("image_credit", 200)
    return v


def _validate(v: dict, action: str, a: Article):
    errors, published_at = [], None
    if not v["title"]:
        errors.append("A headline is required.")
    if a.kind != "collected" and v["kind"] not in Article.EDITORIAL_KINDS:
        errors.append("Choose a valid content type.")
    if v["category_id"] is not None and db.session.get(Category, v["category_id"]) is None:
        errors.append("That category does not exist.")
    if v["author_id"] is not None and db.session.get(Author, v["author_id"]) is None:
        errors.append("That author does not exist.")
    if v["analysis_type"] not in Article.ANALYSIS_TYPES:
        errors.append("Choose a valid analysis format.")
    if v["published_at"]:
        published_at = editor_to_utc(parse_local_datetime(v["published_at"]))  # typed in IST, stored as UTC
        if published_at is None:
            errors.append("The publication date is not valid.")
    if action == "publish":
        if not v["category_id"]:
            errors.append("Choose a category before publishing.")
        if a.kind != "collected" and not strip_tags(v["body"]):
            errors.append("Write the article body before publishing.")
    return errors, published_at


def _form_context(a: Article, v: dict, new: bool, errors=None):
    return dict(a=a, v=v, new=new, errors=errors or [], title="New article" if new else "Edit article",
                categories=Category.query.order_by(Category.sort_order, Category.name).all(),
                authors=Author.query.order_by(Author.name).all())


def _save_article(a: Article, new: bool):
    action = request.form.get("action", "save")
    if action not in ("publish", "save", "unpublish"):
        action = "save"
    v = _values_from_form(a)
    errors, pub_dt = _validate(v, action, a)

    new_image = None
    upload = request.files.get("image")
    if not errors and upload and upload.filename:
        try:
            new_image = save_image(upload)
        except UploadError as exc:
            errors.append(str(exc))
    if errors:
        return render_template("admin/article_form.html", **_form_context(a, v, new, errors)), 400

    old_image = a.featured_image or ""
    for field in ("title", "subtitle", "summary", "body", "category_id", "author_id", "analysis_type", "country",
                  "timeline", "commentary", "references", "tags", "meta_description", "image_alt", "image_credit",
                  "is_featured", "is_editors_pick"):
        setattr(a, field, v[field])
    if a.kind != "collected":
        a.kind = v["kind"]
    if new or v["slug"]:
        a.slug = unique_slug(Article, v["slug"] or v["title"], exclude_id=a.id)

    if action == "publish":
        a.status = "published"
        a.published_at = pub_dt or a.published_at or utcnow()
    else:
        if action == "unpublish":
            a.status = "draft"
        elif new:
            a.status = "draft"
        a.published_at = pub_dt or a.published_at

    if new_image:
        a.featured_image = new_image
    elif "remove_image" in request.form:
        a.featured_image = ""
    if new:
        a.created_by = current_user.id
        db.session.add(a)
    log_action(f"article_{'create' if new else 'update'}_{action}", target=v["title"][:200])
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        if new_image:
            delete_image(new_image)
        return render_template("admin/article_form.html",
                               **_form_context(Article() if new else a, v, new,
                                               ["That URL slug is already in use. Choose another."])), 400
    if old_image and old_image != a.featured_image:
        delete_image(old_image)
    if a.is_scheduled:
        mins = int((a.published_at - utcnow()).total_seconds() // 60) + 1
        flash(f"Saved, but NOT live yet: the publication time (IST) is in the future. It goes live in "
              f"{mins // 60}h {mins % 60}m. Clear the date field and publish again to go live now.", "error")
    else:
        flash({"publish": "Article published.", "unpublish": "Article moved to drafts."}.get(action, "Saved."), "success")
    return redirect(url_for("admin.edit_article", article_id=a.id))


@bp.route("/articles/new", methods=["GET", "POST"])
def new_article():
    a = Article()
    if request.method == "POST":
        return _save_article(a, new=True)
    v = _values_from_article(a)
    mine = Author.query.filter_by(name=current_user.name).first()
    v["author_id"] = mine.id if mine else None
    return render_template("admin/article_form.html", **_form_context(a, v, True))


@bp.route("/articles/<int:article_id>/edit", methods=["GET", "POST"])
def edit_article(article_id):
    a = db.get_or_404(Article, article_id)
    if request.method == "POST":
        return _save_article(a, new=False)
    return render_template("admin/article_form.html", **_form_context(a, _values_from_article(a), False))


@bp.route("/articles/<int:article_id>/preview")
def preview_article(article_id):
    a = db.get_or_404(Article, article_id)
    return render_template("article.html", a=a, related=[], preview=True)


@bp.route("/articles/<int:article_id>/toggle", methods=["POST"])
def toggle_article(article_id):
    a = db.get_or_404(Article, article_id)
    if a.status == "published":
        a.status = "draft"
    else:
        a.status = "published"
        if a.published_at is None or a.published_at > utcnow():
            a.published_at = utcnow()
    log_action(f"article_{a.status}", target=a.title)
    db.session.commit()
    flash("Article published." if a.status == "published" else "Article moved to drafts.", "success")
    return _back("admin.articles")


@bp.route("/articles/<int:article_id>/delete", methods=["POST"])
@admin_required
def delete_article(article_id):
    a = db.get_or_404(Article, article_id)
    image, title = a.featured_image, a.title
    db.session.delete(a)
    log_action("article_delete", target=title)
    db.session.commit()
    delete_image(image)
    flash("Article deleted.", "success")
    return _back("admin.articles")


# --------------------------------------------------------- collected news
@bp.route("/collected")
def collected():
    status = request.args.get("status", "pending")
    if status not in ("pending", "published", "rejected"):
        status = "pending"
    pg = (Article.query.filter_by(kind="collected", status=status).order_by(Article.published_at.desc())
          .paginate(page=_page(), per_page=current_app.config["ADMIN_PER_PAGE"], error_out=False))
    sources = Source.query.order_by(Source.name).all()
    return render_template("admin/collected.html", pg=pg, status=status, sources=sources,
                           newsapi_ready=bool(current_app.config["NEWSAPI_KEY"]), title="Collected news")


@bp.route("/collected/fetch", methods=["POST"])
@limiter.limit("30 per hour")
def collected_fetch():
    source_id = to_int(request.form.get("source_id"))
    if source_id:
        source = db.get_or_404(Source, source_id)
        added, msg = collector.collect_source(source, force=True)
        flash(f"{source.name}: {added} new. {msg}", "error" if msg.startswith("Error") else "success")
        log_action("collected_fetch", target=source.name, detail=msg)
    else:
        results = collector.collect_all(force=True)
        total = sum(n for n, _ in results.values())
        failed = [name for name, (_, msg) in results.items() if msg.startswith("Error")]
        text = f"Fetched {total} new headline(s) from {len(results)} source(s)."
        if failed:
            text += f" {len(failed)} source(s) had errors: {', '.join(failed)[:200]}."
        flash(text, "error" if failed and not total else "success")
        log_action("collected_fetch", target="all sources", detail=f"{total} new")
    db.session.commit()
    return _back("admin.collected")


@bp.route("/collected/bulk", methods=["POST"])
def collected_bulk():
    status = request.form.get("status", "pending")
    status = status if status in ("pending", "published", "rejected") else "pending"
    action = request.form.get("action")
    ids = [i for i in (to_int(x) for x in request.form.getlist("ids")[:200]) if i]
    if action not in ("approve", "reject") or not ids:
        flash("Select at least one headline and choose an action.", "error")
        return _back("admin.collected", status=status)
    now = utcnow()
    count = 0
    for a in Article.query.filter(Article.id.in_(ids), Article.kind == "collected").all():
        if action == "approve":
            a.status = "published"
            if a.published_at is None or a.published_at > now:
                a.published_at = now  # a future feed date would keep it hidden
        else:
            a.status = "rejected"
        count += 1
    log_action(f"collected_{action}", target=f"{count} item(s)")
    db.session.commit()
    flash(f"{count} headline(s) {'published' if action == 'approve' else 'rejected'}.", "success")
    return _back("admin.collected", status=status)


@bp.route("/sources/<int:source_id>/toggle", methods=["POST"])
@admin_required
def toggle_source(source_id):
    s = db.get_or_404(Source, source_id)
    if not s.is_active and s.kind == "newsapi" and not current_app.config["NEWSAPI_KEY"]:
        flash("Set NEWSAPI_KEY before enabling NewsAPI.", "error")
        return _back("admin.collected")
    s.is_active = not s.is_active
    log_action("source_toggle", target=s.name, detail="enabled" if s.is_active else "disabled")
    db.session.commit()
    return _back("admin.collected")


@bp.route("/sources/add", methods=["POST"])
@admin_required
def add_source():
    name = request.form.get("name", "").strip()[:150]
    url = request.form.get("feed_url", "").strip()[:500]
    if not name or not is_http_url(url):
        flash("Enter a feed name and a valid http(s) address.", "error")
    elif not is_public_url(url):
        # SSRF guard: the server fetches this URL, so it must be a public address.
        flash("That address is not a public website (or could not be resolved).", "error")
    elif Source.query.filter_by(feed_url=url).first():
        flash("That feed is already added.", "error")
    elif Source.query.count() >= 50:
        flash("Source limit reached (50).", "error")
    else:
        db.session.add(Source(name=name, kind="rss", feed_url=url, is_active=True))
        log_action("source_add", target=name, detail=url)
        db.session.commit()
        flash("Feed added.", "success")
    return _back("admin.collected")


# -------------------------------------------------------------- categories
def _int_in_range(value, default=0, low=-1000, high=1000):
    n = to_int(value, default)
    return max(low, min(high, n))


@bp.route("/categories", methods=["GET", "POST"])
@admin_required
def categories():
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:80]
        desc = request.form.get("description", "").strip()[:300]
        order = _int_in_range(request.form.get("sort_order"))
        cat_id = to_int(request.form.get("id"))
        if not name:
            flash("A category name is required.", "error")
            return _back("admin.categories")
        clash = Category.query.filter(func.lower(Category.name) == name.lower())
        if cat_id:
            clash = clash.filter(Category.id != cat_id)
        if clash.first():
            flash("A category with that name already exists.", "error")
            return _back("admin.categories")
        if cat_id:
            c = db.get_or_404(Category, cat_id)
            c.name, c.description, c.sort_order = name, desc, order  # slug stays stable: it is part of public URLs
            log_action("category_update", target=name)
        else:
            db.session.add(Category(name=name, slug=unique_slug(Category, name), description=desc, sort_order=order))
            log_action("category_create", target=name)
        db.session.commit()
        flash("Category saved.", "success")
        return _back("admin.categories")
    items = Category.query.order_by(Category.sort_order, Category.name).all()
    return render_template("admin/categories.html", items=items, title="Categories")


@bp.route("/categories/<int:cat_id>/delete", methods=["POST"])
@admin_required
def delete_category(cat_id):
    c = db.get_or_404(Category, cat_id)
    if c.articles.count():
        flash("This category still has articles. Move them to another category first.", "error")
    else:
        log_action("category_delete", target=c.name)
        db.session.delete(c)
        db.session.commit()
        flash("Category deleted.", "success")
    return _back("admin.categories")


# ----------------------------------------------------------------- authors
@bp.route("/authors", methods=["GET", "POST"])
@admin_required
def authors():
    if request.method == "POST":
        name = request.form.get("name", "").strip()[:120]
        title = request.form.get("title", "").strip()[:150]
        bio = request.form.get("bio", "").strip()[:2000]
        author_id = to_int(request.form.get("id"))
        if not name:
            flash("An author name is required.", "error")
            return _back("admin.authors")
        if author_id:
            au = db.get_or_404(Author, author_id)
            au.name, au.title, au.bio = name, title, bio
            log_action("author_update", target=name)
        else:
            db.session.add(Author(name=name, slug=unique_slug(Author, name), title=title, bio=bio))
            log_action("author_create", target=name)
        db.session.commit()
        flash("Author saved.", "success")
        return _back("admin.authors")
    items = Author.query.order_by(Author.name).all()
    return render_template("admin/authors.html", items=items, title="Authors")


@bp.route("/authors/<int:author_id>/delete", methods=["POST"])
@admin_required
def delete_author(author_id):
    au = db.get_or_404(Author, author_id)
    if au.articles.count():
        flash("This author still has articles. Reassign them first.", "error")
    else:
        log_action("author_delete", target=au.name)
        db.session.delete(au)
        db.session.commit()
        flash("Author deleted.", "success")
    return _back("admin.authors")


# ------------------------------------------------------------------ ticker
def _valid_ticker_url(url: str) -> bool:
    if not url:
        return True
    if url.startswith("/"):  # same-site path; reject "//host" and backslash tricks
        return not url.startswith("//") and "\\" not in url and not any(ord(c) < 32 for c in url)
    return is_http_url(url)


@bp.route("/ticker", methods=["GET", "POST"])
def ticker():
    if request.method == "POST":
        text = request.form.get("text", "").strip()[:250]
        url = request.form.get("url", "").strip()[:500]
        if not text:
            flash("Enter the ticker headline.", "error")
        elif not _valid_ticker_url(url):
            flash("The link must be a site path starting with / or a full http(s) address.", "error")
        else:
            db.session.add(TickerItem(text=text, url=url))
            log_action("ticker_add", target=text)
            db.session.commit()
            flash("Added to the ticker.", "success")
        return _back("admin.ticker")
    items = TickerItem.query.order_by(TickerItem.created_at.desc()).limit(100).all()
    return render_template("admin/ticker.html", items=items, title="Breaking ticker")


@bp.route("/ticker/<int:item_id>/<action>", methods=["POST"])
def ticker_action(item_id, action):
    if action not in ("toggle", "delete"):
        abort(404)
    t = db.get_or_404(TickerItem, item_id)
    if action == "toggle":
        t.is_active = not t.is_active
    else:
        db.session.delete(t)
    log_action(f"ticker_{action}", target=t.text)
    db.session.commit()
    return _back("admin.ticker")


# ------------------------------------------------------------- subscribers
@bp.route("/subscribers")
@admin_required
def subscribers():
    term = request.args.get("q", "").strip()[:100]
    q = Subscriber.query
    if term:
        q = q.filter(Subscriber.email.ilike(f"%{escape_like(term)}%", escape="\\"))
    pg = q.order_by(Subscriber.created_at.desc()).paginate(page=_page(), per_page=current_app.config["ADMIN_PER_PAGE"],
                                                          error_out=False)
    return render_template("admin/subscribers.html", pg=pg, term=term, title="Subscribers")


def _csv_cell(value) -> str:
    """Neutralise spreadsheet formula injection (=, +, -, @, tab, CR)."""
    value = str(value)
    return "'" + value if value[:1] in ("=", "+", "-", "@", "\t", "\r") else value


@bp.route("/subscribers/export.csv")
@admin_required
def export_subscribers():
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["email", "subscribed_at_utc"])
    for s in Subscriber.query.filter_by(is_active=True).order_by(Subscriber.created_at.desc()):
        writer.writerow([_csv_cell(s.email), s.created_at.strftime("%Y-%m-%d %H:%M")])
    log_action("subscribers_export")
    db.session.commit()
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=subscribers.csv"})


@bp.route("/subscribers/<int:sub_id>/delete", methods=["POST"])
@admin_required
def delete_subscriber(sub_id):
    s = db.get_or_404(Subscriber, sub_id)
    log_action("subscriber_delete", target=s.email)
    db.session.delete(s)
    db.session.commit()
    flash("Subscriber removed.", "success")
    return _back("admin.subscribers")


# -------------------------------------------------------------------- logs
@bp.route("/logs")
@admin_required
def logs():
    pg = AdminLog.query.order_by(AdminLog.created_at.desc()).paginate(page=_page(), per_page=PER_PAGE_LOGS,
                                                                      error_out=False)
    return render_template("admin/logs.html", pg=pg, title="Activity log")
