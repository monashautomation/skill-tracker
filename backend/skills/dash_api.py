"""Simple actions from the Automation Dashboard, as the signed-in person.

POST /api/dash/v1/engagement/ {points, description} -> 201 {id, status: "pending", path}
Submits a points claim exactly as the website's Points page does: it counts only once
leadership approves it. 401 bad token, 403 not an active member, 400 bad input, 503 off.
"""
import json

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import person_token
from .directory import DirectoryError, sync_person_by_sub
from .http import MAX_DESCRIPTION, clean_points
from .models import Member
from .services import submit_points_claim


def _member_for(sub: str) -> Member | None:
    member = Member.objects.filter(authentik_sub=sub).first()
    if member is None:
        try:
            member = sync_person_by_sub(sub)
        except DirectoryError:
            member = None
    return member if member and not member.archived_at else None


@csrf_exempt  # token-authenticated, no cookies
@require_POST
def engagement(request):
    if not person_token.configured():
        return JsonResponse({"error": "not configured"}, status=503)
    token = person_token.bearer(request.headers.get("Authorization", ""))
    sub = person_token.verify(token) if token else None
    if not sub:
        return JsonResponse({"error": "unauthorized"}, status=401)

    try:
        body = json.loads(request.body or b"{}")
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JsonResponse({"error": "invalid input"}, status=400)
    points, err = clean_points(body.get("points"))
    description = str(body.get("description") or "").strip()
    if err or not description or len(description) > MAX_DESCRIPTION:
        return JsonResponse(
            {"error": f"Give a positive number of points and say what they're for (up to {MAX_DESCRIPTION} characters)."},
            status=400,
        )

    member = _member_for(sub)
    if member is None:
        return JsonResponse({"error": "not an active member"}, status=403)
    claim = submit_points_claim(member=member, points=points, description=description)
    return JsonResponse({"id": claim.pk, "status": claim.status, "path": "/points/"}, status=201)
