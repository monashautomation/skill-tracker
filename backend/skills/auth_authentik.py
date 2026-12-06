"""Authentik OIDC login (hand-rolled authorization-code flow): the only way to sign in.

Serves the website (Django session) and the training site (`/api/auth/login/`, which ends
by handing FRONTEND_URL a signed session token). Who someone is comes from Directory by
their Authentik `sub`; email is never used to match people.

Plain `requests` on purpose: Cloudflare in front of the org's Authentik blocks
some OIDC client libraries. The redirect URI is built from SITE_URL, never from
the request host (the pod's proxy does not forward Host).
"""
import logging
import secrets
import urllib.parse

import requests
from django.conf import settings
from django.http import HttpResponse, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_http_methods

from .directory import DirectoryError, sync_person_by_email, sync_person_by_sub
from .middleware import issue_session_token, resolve_session_token
from .models import Member

log = logging.getLogger(__name__)
TIMEOUT = 10
_oidc_config: dict = {}


def _oidc() -> dict:
    """Discovery document, cached in-process."""
    if not _oidc_config:
        url = settings.AUTHENTIK_ISSUER.rstrip("/") + "/.well-known/openid-configuration"
        r = requests.get(url, timeout=TIMEOUT)
        r.raise_for_status()
        _oidc_config.update(r.json())
    return _oidc_config


def _redirect_uri() -> str:
    return settings.SITE_URL + "/auth/callback/"


def _safe_next(value: str) -> str:
    ok = value.startswith("/") and url_has_allowed_host_and_scheme(value, allowed_hosts=None)
    return value if ok else "/"


def not_in_directory():
    return HttpResponse("You're not in the Monash Automation directory.", status=403,
                        content_type="text/plain; charset=utf-8")


def _log_in(request, member: Member, next_url: str = "/", groups=()):
    issue_token = request.session.pop("issue_token", False)
    request.session.cycle_key()
    request.session["member_id"] = member.pk
    # Authentik groups decide leadership (perms.is_leadership); refreshed every login.
    request.session["ak_groups"] = [str(g) for g in groups if isinstance(g, str)][:200]
    member.last_login_at = timezone.now()
    member.save(update_fields=["last_login_at"])
    if issue_token and settings.FRONTEND_URL:
        return HttpResponseRedirect(f"{settings.FRONTEND_URL}#token={issue_session_token(member)}")
    return redirect(next_url)


def _member_for_email(email: str) -> Member | None:
    """Dev login only: active member by email, pulling them from the directory if not yet synced."""
    member = Member.objects.filter(email__iexact=email, archived_at__isnull=True).first()
    if not member:
        member = sync_person_by_email(email)
    return member if member and not member.archived_at else None


def _member_for_sub(sub: str) -> Member | None:
    """Active member for an Authentik sub, fresh from Directory. If Directory can't be asked,
    the member who signed in with this sub before (still active) gets in."""
    try:
        member = sync_person_by_sub(sub)
    except DirectoryError:
        log.warning("authentik: directory unavailable; falling back to the stored sub")
        member = Member.objects.filter(authentik_sub=sub).first()
    return member if member and not member.archived_at else None


@require_GET
def login(request):
    next_url = _safe_next(request.GET.get("next", ""))
    if settings.DEBUG and settings.DEV_LOGIN_EMAIL:  # dev shortcut; never on in production
        member = _member_for_email(settings.DEV_LOGIN_EMAIL)
        return _log_in(request, member, next_url) if member else not_in_directory()
    if not (settings.AUTHENTIK_ISSUER and settings.AUTHENTIK_CLIENT_ID):
        return HttpResponse("Authentik login is not configured.", status=503)
    try:
        authorize = _oidc()["authorization_endpoint"]
    except (requests.RequestException, ValueError, KeyError):
        return HttpResponse("Login provider unreachable.", status=502)
    state = secrets.token_urlsafe(24)
    request.session["oauth_state"] = state
    request.session["oauth_next"] = next_url
    params = {
        "client_id": settings.AUTHENTIK_CLIENT_ID,
        "redirect_uri": _redirect_uri(),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
    }
    return HttpResponseRedirect(f"{authorize}?{urllib.parse.urlencode(params)}")


@require_GET
def callback(request):
    expected = request.session.pop("oauth_state", "")
    next_url = _safe_next(request.session.pop("oauth_next", "/"))
    code, state = request.GET.get("code", ""), request.GET.get("state", "")
    if not (code and expected and secrets.compare_digest(state.encode(), expected.encode())):
        return HttpResponse("Invalid login state. Please try again.", status=400)
    try:
        cfg = _oidc()
        token = requests.post(cfg["token_endpoint"], data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _redirect_uri(),
            "client_id": settings.AUTHENTIK_CLIENT_ID,
            "client_secret": settings.AUTHENTIK_CLIENT_SECRET,
        }, timeout=TIMEOUT)
        token.raise_for_status()
        info = requests.get(cfg["userinfo_endpoint"], timeout=TIMEOUT, headers={
            "Authorization": f"Bearer {token.json()['access_token']}"})
        info.raise_for_status()
        claims = info.json()
        sub = str(claims.get("sub") or "").strip()
        groups = claims.get("groups") or []
    except (requests.RequestException, ValueError, KeyError):
        log.warning("authentik: code exchange failed")
        return HttpResponse("Login failed. Please try again.", status=502)
    member = _member_for_sub(sub) if sub else None
    return _log_in(request, member, next_url, groups) if member else not_in_directory()


@require_GET
def api_login(request):
    """Training site sign-in: the same Authentik flow, ending at FRONTEND_URL#token=<session token>."""
    if not settings.FRONTEND_URL:
        return JsonResponse({"error": "FRONTEND_URL is not configured"}, status=503)
    request.session["issue_token"] = True
    return login(request)


@require_GET
def whoami(request):
    """Resolve a training-site session token (X-Auth-Token header). /api/auth/ is outside the
    token middleware, so the token is checked here."""
    token = request.headers.get("X-Auth-Token", "")
    member = resolve_session_token(token) if token else None
    if not member:
        return JsonResponse({"error": "not logged in"}, status=401)
    return JsonResponse({
        "discord_id": member.discord_id,
        "display_name": member.display_name or member.discord_username,
        "is_admin": member.is_admin,
    })


@require_http_methods(["GET", "POST"])
def logout(request):
    request.session.flush()
    # ?signedout stops the login page from signing straight back in.
    return redirect(f"{reverse('login')}?signedout")
