
import logging
import secrets

from django.conf import settings
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.authtoken.models import Token

_log = logging.getLogger(__name__)


def _send_pin(to_email, handle, pin):
    if not to_email:
        return False
    try:
        from html import escape
        from django.core.mail import EmailMultiAlternatives
        from django.core.mail.message import make_msgid
        sender = settings.DEFAULT_FROM_EMAIL
        domain = sender.rsplit("@", 1)[-1] if "@" in sender else None
        server = domain or ""
        ttl = EmailPin.PIN_TTL_MINUTES
        text = (f"Your HOPLITA verification code is:\n\n    {pin}\n\n"
                f"It is for the account '{handle}' on the server {server}, and it "
                f"expires in {ttl} minutes.\n\n"
                f"If you did not sign up, ignore this message: without the code "
                f"nothing is activated.\n")
        html = (
            '<div style="font-family:-apple-system,Segoe UI,Helvetica,Arial,'
            'sans-serif;max-width:480px;margin:0 auto;color:#0f172a">'
            '<p style="font-size:15px">Your HOPLITA verification code is:</p>'
            f'<p style="font-size:32px;font-weight:700;letter-spacing:6px;'
            f'font-family:Menlo,Consolas,monospace;margin:18px 0">{escape(pin)}</p>'
            f'<p style="font-size:14px">It is for the account <b>{escape(handle)}</b> '
            f'on the server <b>{escape(server)}</b>, and it expires in {ttl} '
            'minutes.</p>'
            '<p style="font-size:13px;color:#475569">If you did not sign up, '
            'ignore this message: without the code nothing is activated.</p>'
            '</div>')
        msg = EmailMultiAlternatives(
            subject=f"{pin} is your HOPLITA verification code",
            body=text, from_email=sender, to=[to_email],
            headers={"Message-ID": make_msgid(domain=domain),
                     "Auto-Submitted": "auto-generated"})
        msg.attach_alternative(html, "text/html")
        sent = msg.send(fail_silently=False)
        return bool(sent)
    except Exception as e:
        _log.error("could not send the verification email to %s: %s",
                   handle, e)
        return False

from .models import (Identity, EmailPin, Contact, Envelope,
                     SpawnToken, LoginChallenge, QuotaTier, RegistrationPolicy,
                     InviteCode)
from . import services
from .push import notify_user, reset_live



@api_view(["POST"])
@permission_classes([AllowAny])
def register(request):
    data = request.data

    from .models import BannedEmail
    if BannedEmail.is_banned(data.get("email")):
        return Response({"error": "banned",
                         "message": "This email is banned on this server."},
                        status=403)

    mode = RegistrationPolicy.current().mode
    invite = None
    if mode == RegistrationPolicy.CLOSED:
        return Response(
            {"error": "registration_closed",
             "message": "This server is not accepting new accounts."}, status=403)
    if mode == RegistrationPolicy.INVITE:
        given = str(data.get("invite") or "").strip()
        for c in InviteCode.objects.all():
            if given and secrets.compare_digest(given, c.code):
                invite = c
        if invite is None:
            return Response(
                {"error": "invite_required",
                 "message": "You need an invitation code to register on this "
                            "server."}, status=403)
        if invite.state != "usable":
            return Response(
                {"error": "invite_spent", "state": invite.state,
                 "message": f"That invitation code is {invite.state}. Ask the "
                            f"person who gave it to you for a new one."},
                status=403)

    required = ["handle", "email", "public_key"]
    missing = [f for f in required if not data.get(f)]
    if missing:
        return Response({"error": f"Missing fields: {', '.join(missing)}"}, status=400)

    handle = data["handle"].strip().lower()
    if Identity.objects.filter(handle=handle).exists():
        return Response({"error": "That handle already exists"}, status=409)
    if User.objects.filter(username=handle).exists():
        return Response({"error": "That user already exists"}, status=409)

    try:
        with transaction.atomic():
            if invite is not None and not invite.spend():
                return Response(
                    {"error": "invite_spent", "state": "used up",
                     "message": "That invitation code is used up. Ask the "
                                "person who gave it to you for a new one."},
                    status=403)
            user = User.objects.create_user(username=handle, email=data["email"])
            pwd = data.get("password")
            if pwd:
                user.set_password(pwd)
            else:
                user.set_unusable_password()
            user.save()
            Identity.objects.create(
                user=user, handle=handle,
                public_key=data["public_key"],
                sign_pub=str(data.get("sign_pub") or "")[:128],
                fingerprint=data.get("fingerprint", ""),
                tier=QuotaTier.get_default(),
                invite=invite,
            )
    except IntegrityError:
        return Response({"error": "Could not create the user"}, status=409)

    pin_obj = EmailPin.objects.create(user=user, pin=EmailPin.generate_pin())

    email_sent = _send_pin(user.email, handle, pin_obj.pin)

    if getattr(settings, "FED_EXPOSE_DEV_PIN", False):
        _log.warning("[DEV] verification PIN for %s: %s", handle, pin_obj.pin)

    body = {
        "ok": True,
        "handle": handle,
        "email_sent": email_sent,
        "message": ("Account created. Verify with the PIN sent to your email."
                    if email_sent else
                    "Account created, but the verification email could NOT be "
                    "sent. Ask the server admin for your PIN — you cannot log "
                    "in until the account is verified."),
    }
    if getattr(settings, "FED_EXPOSE_DEV_PIN", False):
        body["dev_pin"] = pin_obj.pin
    return Response(body, status=201)


@api_view(["POST"])
@permission_classes([AllowAny])
def verify_email(request):
    handle = (request.data.get("handle") or "").strip().lower()
    pin = (request.data.get("pin") or "").strip()
    try:
        identity = Identity.objects.get(handle=handle)
    except Identity.DoesNotExist:
        return Response({"error": "Handle not found"}, status=404)

    pin_obj = (EmailPin.objects.filter(user=identity.user, pin=pin, used=False)
               .order_by("-created_at").first())
    if pin_obj and not pin_obj.is_expired:
        return _verified(identity)
    from datetime import timedelta
    ttl = timezone.now() - timedelta(minutes=EmailPin.PIN_TTL_MINUTES)
    live = EmailPin.objects.filter(user=identity.user, created_at__gte=ttl)
    if identity.email_verified or live.exists():
        return Response({"error": "Wrong PIN"}, status=400)
    from django.core.cache import cache
    key = f"pin-resend:{identity.pk}"
    sent_lately = cache.get(key) or []
    import time
    now = time.time()
    sent_lately = [t for t in sent_lately if now - t < 3600]
    resent = False
    if len(sent_lately) < 5 and (not sent_lately or now - sent_lately[-1] >= 60):
        fresh = EmailPin.objects.create(user=identity.user, pin=EmailPin.generate_pin())
        resent = _send_pin(identity.user.email, identity.handle, fresh.pin)
        sent_lately.append(now)
        cache.set(key, sent_lately, 3600)
    return Response({"error": "PIN expired", "resent": resent,
                     "message": ("That code expired. A new one was sent to the "
                                 "same email." if resent else
                                 "That code expired. Wait a minute and try "
                                 "again: a new one will be sent.")},
                    status=400)


def _verified(identity):
    EmailPin.objects.filter(user=identity.user).delete()
    identity.email_verified = True
    identity.save(update_fields=["email_verified"])
    return Response({"ok": True, "message": "Email verified"})


@api_view(["POST"])
@permission_classes([AllowAny])
def login_challenge(request):
    import os as _os, base64 as _b64, sys as _sys
    from datetime import timedelta
    handle = (request.data.get("handle") or "").strip().lower()
    try:
        identity = Identity.objects.get(handle=handle)
    except Identity.DoesNotExist:
        return Response({"error": "Handle not found"}, status=404)
    if not identity.email_verified:
        return Response({"error": "Email not verified"}, status=403)
    _sys.path.insert(0, _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__))))
    try:
        import hoplita_crypto as crypto
    except ImportError as e:
        return Response({"error": f"The server is missing a dependency: {e}. "
                         "Install requirements.txt (pynacl included)."}, status=500)
    nonce = _b64.urlsafe_b64encode(_os.urandom(32)).decode("utf-8").rstrip("=")
    try:
        blob = crypto.seal_for(identity.public_key, {"nonce": nonce})
    except Exception as e:
        return Response({"error": f"Could not encrypt the challenge: {e}"}, status=500)
    LoginChallenge.objects.filter(identity=identity, used=False).update(used=True)
    LoginChallenge.objects.create(
        identity=identity, nonce=nonce,
        expires_at=timezone.now() + timedelta(minutes=2))
    return Response({"ok": True, "challenge": blob})


@api_view(["POST"])
@permission_classes([AllowAny])
def login_verify(request):
    handle = (request.data.get("handle") or "").strip().lower()
    nonce = request.data.get("nonce") or ""
    try:
        identity = Identity.objects.get(handle=handle)
    except Identity.DoesNotExist:
        return Response({"error": "Handle not found"}, status=404)
    ch = (LoginChallenge.objects
          .filter(identity=identity, nonce=nonce, used=False)
          .order_by("-created_at").first())
    if not ch or not ch.is_usable:
        return Response({"error": "Challenge invalid or expired"}, status=401)
    LoginChallenge.objects.filter(identity=identity).filter(
        Q(pk=ch.pk) | Q(used=True) | Q(expires_at__lt=timezone.now())).delete()
    token, _ = Token.objects.get_or_create(user=identity.user)
    identity.touch()
    return Response({"ok": True, "token": token.key, "handle": handle,
                     "public_key": identity.public_key})


@api_view(["POST"])
@permission_classes([AllowAny])
def login(request):
    handle = (request.data.get("handle") or "").strip().lower()
    password = request.data.get("password") or ""
    from django.contrib.auth import authenticate
    user = authenticate(username=handle, password=password)
    if not user:
        return Response({"error": "Invalid credentials"}, status=401)
    identity = getattr(user, "identity", None)
    if identity and not identity.email_verified:
        return Response({"error": "Email not verified"}, status=403)

    token, _ = Token.objects.get_or_create(user=user)
    if identity:
        identity.touch()
    return Response({
        "ok": True, "token": token.key, "handle": handle,
        "public_key": identity.public_key if identity else None,
    })



@api_view(["POST"])
@permission_classes([IsAuthenticated])
def heartbeat(request):
    identity = request.user.identity
    identity.touch()
    return Response({"ok": True, "last_seen": identity.last_seen.isoformat()})



@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_public_key(request, handle):
    payload, status = services.svc_get_key(request.user.identity,
                                           {"handle": handle})
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def add_contact(request):
    payload, status = services.svc_add_contact(request.user.identity,
                                               request.data)
    if status == 201 and payload.get("peer_id"):
        notify_user(payload["peer_id"], "contact.update",
                    {"from": request.user.identity.handle,
                     "status": payload.get("status")})
    payload.pop("peer_id", None)
    return Response(payload, status=status)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def accept_contact(request):
    payload, status = services.svc_accept_contact(request.user.identity,
                                                  request.data)
    if status == 200 and payload.get("peer_id"):
        notify_user(payload["peer_id"], "contact.update",
                    {"from": request.user.identity.handle,
                     "status": "accepted"})
    payload.pop("peer_id", None)
    return Response(payload, status=status)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def publish_sign_key(request):
    payload, status = services.svc_publish_sign_key(request.user.identity,
                                                    request.data)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def attest_contact(request):
    payload, status = services.svc_attest_contact(request.user.identity,
                                                  request.data)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def grant_folder(request):
    payload, status = services.svc_grant_folder(request.user.identity,
                                                request.data)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def deregister(request):
    me = request.user.identity
    me_user = me.user

    child_ids = list(SpawnToken.objects.filter(owner=me, child__isnull=False)
                     .values_list("child_id", flat=True))
    revoked_children = 0
    for cid in set(child_ids):
        try:
            child = Identity.objects.get(id=cid)
            cu = child.user
            Token.objects.filter(user=cu).delete()
            Contact.objects.filter(Q(owner=child) | Q(peer=child)).delete()
            Envelope.objects.filter(Q(sender=child) | Q(recipient=child)).delete()
            child.delete()
            cu.delete()
            revoked_children += 1
        except Identity.DoesNotExist:
            pass

    Contact.objects.filter(Q(owner=me) | Q(peer=me)).delete()
    Envelope.objects.filter(Q(sender=me) | Q(recipient=me)).delete()
    SpawnToken.objects.filter(owner=me).delete()

    Token.objects.filter(user=me_user).delete()
    handle = me.handle
    me.delete()
    me_user.delete()
    return Response({"ok": True, "left": handle,
                     "revoked_children": revoked_children})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def remove_contact(request):
    payload, status = services.svc_remove_contact(request.user.identity,
                                                  request.data)
    if status == 200 and payload.get("peer_id"):
        notify_user(payload["peer_id"], "contact.update",
                    {"from": request.user.identity.handle,
                     "status": "removed"})
        reset_live(request.user.identity.id, payload["peer_id"])
    payload.pop("peer_id", None)
    return Response(payload, status=status)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def revoke_child(request):
    me = request.user.identity
    child_handle = (request.data.get("handle") or "").strip().lower()
    try:
        child = Identity.objects.get(handle=child_handle)
    except Identity.DoesNotExist:
        return Response({"error": "Child not found"}, status=404)

    if not SpawnToken.objects.filter(owner=me, child=child).exists():
        return Response({"error": f"'{child_handle}' is not one of your children"}, status=403)

    child_user = child.user
    Token.objects.filter(user=child_user).delete()
    Contact.objects.filter(Q(owner=me, peer=child) | Q(owner=child, peer=me)).delete()
    Envelope.objects.filter(
        Q(sender=me, recipient=child) | Q(sender=child, recipient=me)).delete()
    SpawnToken.objects.filter(owner=me, child=child).update(child=None)
    child.delete()
    child_user.delete()
    return Response({"ok": True, "revoked": child_handle})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_contacts(request):
    payload, status = services.svc_list_contacts(request.user.identity, {})
    return Response(payload, status=status)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def set_permissions(request):
    payload, status = services.svc_set_permissions(request.user.identity,
                                                   request.data)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_spawn_token(request):
    me = request.user.identity
    from . import quotas
    err = quotas.check_quota(me, "children", incoming=1)
    if err:
        return Response(err[0], status=err[1])
    label = (request.data.get("label") or "").strip()[:120]
    raw = SpawnToken.new_raw_token()
    tok = SpawnToken.objects.create(
        owner=me, token_hash=SpawnToken.hash_token(raw), label=label,
        expires_at=timezone.now() + timezone.timedelta(
            minutes=SpawnToken.TOKEN_TTL_MINUTES))
    return Response({
        "ok": True,
        "token": raw,
        "label": label,
        "expires_at": tok.expires_at.isoformat(),
        "spawn_id": tok.id,
    }, status=201)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def set_spawn_kit(request):
    me = request.user.identity
    kit = request.data.get("kit")
    if not isinstance(kit, str) or len(kit) > SpawnToken.KIT_MAX_CHARS:
        return Response({"error": "kit must be a string of at most "
                                  f"{SpawnToken.KIT_MAX_CHARS} characters"},
                        status=400)
    try:
        tok = SpawnToken.objects.get(id=request.data.get("spawn_id"), owner=me)
    except (SpawnToken.DoesNotExist, ValueError, TypeError):
        return Response({"error": "No such token"}, status=404)
    if not tok.is_usable:
        return Response({"error": "Token already used or expired"}, status=403)
    tok.kit = kit
    tok.save(update_fields=["kit"])
    return Response({"ok": True})


@api_view(["POST"])
@permission_classes([AllowAny])
def redeem_spawn_token(request):
    token_raw = request.data.get("token") or ""
    handle = (request.data.get("handle") or "").strip().lower()
    public_key = request.data.get("public_key") or ""
    if not (token_raw and handle and public_key):
        return Response({"error": "Missing fields (token, handle, public_key)"}, status=400)

    try:
        tok = SpawnToken.objects.get(token_hash=SpawnToken.hash_token(token_raw))
    except SpawnToken.DoesNotExist:
        return Response({"error": "Invalid token"}, status=401)
    if not tok.is_usable:
        reason = "already used" if tok.redeemed else "expired"
        return Response({"error": f"Token {reason}"}, status=403)

    if Identity.objects.filter(handle=handle).exists() or \
       User.objects.filter(username=handle).exists():
        return Response({"error": "That handle already exists"}, status=409)

    owner = tok.owner
    user = User.objects.create_user(username=handle, email="")
    user.set_unusable_password()
    user.save(update_fields=["password"])
    child = Identity.objects.create(
        user=user, handle=handle, public_key=public_key,
        fingerprint=request.data.get("fingerprint", ""),
        email_verified=True,
        tier=QuotaTier.get_default(),
    )

    Contact.objects.update_or_create(
        owner=owner, peer=child,
        defaults={"status": Contact.ACCEPTED, "trust_level": Contact.TRUST_OPEN})
    Contact.objects.update_or_create(
        owner=child, peer=owner,
        defaults={"status": Contact.ACCEPTED, "trust_level": Contact.TRUST_OPEN})

    kit = tok.kit
    tok.redeemed = True
    tok.redeemed_at = timezone.now()
    tok.child = child
    tok.kit = ""
    tok.save(update_fields=["redeemed", "redeemed_at", "child", "kit"])

    child.touch()
    session_token, _ = Token.objects.get_or_create(user=user)
    return Response({
        "ok": True,
        "handle": handle,
        "token": session_token.key,
        "owner": owner.handle,
        "kit": kit,
    }, status=201)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_children(request):
    me = request.user.identity
    children = Identity.objects.filter(spawned_from__owner=me).distinct()
    return Response({"ok": True, "children": [
        {"handle": c.handle, "public_key": c.public_key,
         "online": c.is_online,
         "last_seen": c.last_seen.isoformat() if c.last_seen else None}
        for c in children]})



@api_view(["POST"])
@permission_classes([IsAuthenticated])
def send_envelope(request):
    payload, status = services.svc_send_envelope(request.user.identity,
                                                 request.data)
    if status == 201:
        notify_user(payload.pop("recipient_id"), "envelope.new",
                    payload.pop("notice"))
    return Response(payload, status=status)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def ack_envelopes(request):
    payload, status = services.svc_ack_envelopes(request.user.identity,
                                                 request.data)
    return Response(payload, status=status)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def fetch_inbox(request):
    payload, status = services.svc_fetch_inbox(
        request.user.identity, dict(request.query_params.items()))
    return Response(payload, status=status)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def withdraw_envelopes(request):
    payload, status = services.svc_withdraw_envelopes(request.user.identity,
                                                      request.data)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def share_folder(request):
    payload, status = services.svc_share_folder(request.user.identity,
                                                request.data)
    if status == 201:
        notify_user(payload.pop("peer_id"), "folder.shared",
                    {"from": request.user.identity.handle,
                     "folder_name": payload.get("folder_name"),
                     "kind": payload.get("kind")})
    return Response(payload, status=status)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def accept_folder(request):
    payload, status = services.svc_accept_folder(request.user.identity,
                                                 request.data)
    if status == 200:
        notify_user(payload.pop("peer_id"), "folder.accepted",
                    {"by": request.user.identity.handle,
                     "folder_name": payload.get("folder_name"),
                     "kind": payload.get("kind")})
    return Response(payload, status=status)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def unshare_folder(request):
    payload, status = services.svc_unshare_folder(request.user.identity,
                                                  request.data)
    if status == 200:
        for pid in payload.pop("peer_ids", []):
            notify_user(pid, "folder.unshared",
                        {"by": request.user.identity.handle,
                         "folder_name": payload.get("folder_name"),
                         "kind": payload.get("kind")})
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def publish_folder(request):
    payload, status = services.svc_publish_folder(request.user.identity,
                                                  request.data)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def unpublish_folder(request):
    payload, status = services.svc_unpublish_folder(request.user.identity,
                                                    request.data)
    return Response(payload, status=status)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def public_folders(request):
    payload, status = services.svc_public_folders(
        request.user.identity, dict(request.query_params.items()))
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def subscribe_folder(request):
    payload, status = services.svc_subscribe_folder(request.user.identity,
                                                    request.data)
    if status == 201:
        notify_user(payload.pop("owner_id"), "folder.subscribed",
                    {"by": request.user.identity.handle,
                     "folder_id": payload.get("folder_id"),
                     "folder_name": payload.get("folder_name"),
                     "subscribers": payload.get("subscribers")})
    else:
        payload.pop("owner_id", None)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def unsubscribe_folder(request):
    payload, status = services.svc_unsubscribe_folder(request.user.identity,
                                                      request.data)
    return Response(payload, status=status)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def list_folders(request):
    payload, status = services.svc_list_folders(request.user.identity, {})
    return Response(payload, status=status)

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def sync_pull(request):
    payload, status = services.svc_sync_pull(request.user.identity,
                                             request.query_params)
    return Response(payload, status=status)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def sync_pull_part(request):
    payload, status = services.svc_sync_pull_part(request.user.identity,
                                                  request.query_params)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sync_push_begin(request):
    payload, status = services.svc_sync_push_begin(request.user.identity, request.data)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sync_push_part(request):
    payload, status = services.svc_sync_push_part(request.user.identity, request.data)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sync_push_commit(request):
    payload, status = services.svc_sync_push_commit(request.user.identity, request.data)
    return Response(payload, status=status)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def sync_push(request):
    payload, status = services.svc_sync_push(request.user.identity, request.data)
    return Response(payload, status=status)


@api_view(["GET"])
@permission_classes([AllowAny])
def protocol_info(request):
    from . import protocol
    return Response(protocol.hello(), status=200)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def motd(request):
    payload, status = services.svc_motd(request.user.identity, {})
    return Response(payload, status=status)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def notices(request):
    payload, status = services.svc_notices(request.user.identity, {})
    return Response(payload, status=status)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def quota(request):
    payload, status = services.svc_quota(request.user.identity, {})
    return Response(payload, status=status)



def _ar_view(fn, method):
    @api_view([method])
    @permission_classes([IsAuthenticated])
    def view(request):
        params = (dict(request.query_params.items()) if method == "GET"
                  else request.data)
        payload, status = fn(request.user.identity, params)
        return Response(payload, status=status)
    view.__name__ = fn.__name__.replace("svc_", "")
    view.__doc__ = fn.__doc__
    return view


from . import research as _research

ar_publish = _ar_view(_research.svc_ar_publish, "POST")
ar_cards = _ar_view(_research.svc_ar_cards, "GET")
ar_card = _ar_view(_research.svc_ar_card, "GET")
ar_finish = _ar_view(_research.svc_ar_finish, "POST")
ar_join = _ar_view(_research.svc_ar_join, "POST")
ar_leave = _ar_view(_research.svc_ar_leave, "POST")
ar_decide = _ar_view(_research.svc_ar_decide, "POST")
ar_claim = _ar_view(_research.svc_ar_claim, "POST")
ar_queue = _ar_view(_research.svc_ar_queue, "GET")
ar_decline = _ar_view(_research.svc_ar_decline, "POST")
ar_claim_get = _ar_view(_research.svc_ar_claim_get, "GET")
ar_check = _ar_view(_research.svc_ar_check, "POST")
ar_standard = _ar_view(_research.svc_ar_standard, "GET")
ar_feed = _ar_view(_research.svc_ar_feed, "GET")
