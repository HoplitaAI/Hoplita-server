import hashlib
import json
import os
import random
import re
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .models import (Identity, ResearchCard, ResearchMember, ResearchClaim,
                     ResearchCheck, ResearchStandard, ResearchEvent,
                     ResearchAssignment)

MAX_CARD_BYTES = int(os.environ.get("HOPLITA_AR_MAX_CARD_BYTES") or 64_000)
MAX_PATCH_BYTES = int(os.environ.get("HOPLITA_AR_MAX_PATCH_BYTES") or 2_000_000)
MAX_CLAIM_ATT_BYTES = int(os.environ.get("HOPLITA_AR_MAX_CLAIM_ATT_BYTES") or 512_000)
FEED_PAGE = 200
ACTIVE_S = int(os.environ.get("HOPLITA_AR_ACTIVE_S") or 600)
DEFAULT_VERIFIERS = 3
DEFAULT_VERIFY_HOURS = 2
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,79}$")


def _h(v):
    return (v or "").strip().lower()


def _payload(att, cap):
    if not isinstance(att, str) or not att or len(att) > cap:
        return None
    try:
        obj = json.loads(att)
    except ValueError:
        return None
    if not isinstance(obj, dict) or not isinstance(obj.get("payload"), dict) \
            or not isinstance(obj.get("sig"), str):
        return None
    return obj["payload"]


def _card(key):
    cid, _, ver = (key or "").strip().partition("@")
    try:
        return ResearchCard.objects.select_related("owner").get(
            card_id=cid, version=int(ver))
    except (ValueError, ResearchCard.DoesNotExist):
        return None


def _contacts(a, b):
    from .services import contact_ids_of
    return b.id in contact_ids_of(a)


def _visible(me, rc):
    if rc.owner_id == me.id:
        return True
    if not rc.listed:
        return ResearchMember.objects.filter(card=rc, member=me).exists()
    if rc.visibility == ResearchCard.VIS_PUBLIC:
        return True
    return _contacts(rc.owner, me) or ResearchMember.objects.filter(card=rc, member=me).exists()


def _membership(me, rc):
    m = ResearchMember.objects.filter(card=rc, member=me).first()
    return m.status if m else None


def _joined(me, rc):
    return _membership(me, rc) == ResearchMember.JOINED


def _event(rc, kind, data, recipient=None):
    ResearchEvent.objects.create(card=rc, kind=kind, data=data, recipient=recipient)


def _summary(me, rc):
    c = rc.card or {}
    return {"key": rc.key, "owner": rc.owner.handle,
            "objective": c.get("objective", ""), "metric": c.get("metric") or {},
            "platform": c.get("platform") or {}, "visibility": rc.visibility,
            "standards": rc.current_seq(), "finished": rc.finished,
            "listed": rc.listed,
            "members": rc.members.filter(status=ResearchMember.JOINED).count(),
            "membership": _membership(me, rc)}



def svc_ar_publish(me, params):
    att = params.get("attestation")
    card = _payload(att, MAX_CARD_BYTES)
    if card is None:
        return {"error": "bad_card", "message": "Not a signed card."}, 400
    if _h(card.get("owner")) != me.handle:
        return {"error": "not_owner",
                "message": "A card is published by its owner."}, 403
    cid = str(card.get("id") or "")
    ver = card.get("version")
    if not _ID_RE.match(cid) or not isinstance(ver, int) or ver < 1:
        return {"error": "bad_card",
                "message": "The card needs an id (a-z, 0-9, . _ -) and a version >= 1."}, 400
    vis = card.get("visibility") or ResearchCard.VIS_PUBLIC
    if vis not in (ResearchCard.VIS_PUBLIC, ResearchCard.VIS_CONTACTS):
        return {"error": "bad_card", "message": "visibility is public or contacts."}, 400
    if ResearchCard.objects.filter(card_id=cid, version=ver).exists():
        return {"error": "card_exists",
                "message": f"{cid}@{ver} exists; a change is a new version."}, 409
    rc = ResearchCard.objects.create(owner=me, card_id=cid, version=ver,
                                     card=card, attestation=att, visibility=vis)
    ResearchMember.objects.create(card=rc, member=me, status=ResearchMember.JOINED)
    return {"ok": True, "key": rc.key}, 201


def svc_ar_cards(me, params=None):
    q = _h((params or {}).get("q"))
    out = []
    for rc in ResearchCard.objects.select_related("owner").all()[:500]:
        if not _visible(me, rc):
            continue
        if not rc.listed and rc.owner_id != me.id and not _joined(me, rc):
            continue
        s = _summary(me, rc)
        if q and q not in (s["objective"] + " " + s["key"] + " " + s["owner"]).lower():
            continue
        out.append(s)
    return {"cards": out}, 200


def svc_ar_card(me, params):
    rc = _card(params.get("key"))
    if rc is None or not _visible(me, rc):
        return {"error": "no_card", "message": "No such card."}, 404
    s = _summary(me, rc)
    s.update(card=rc.card, attestation=rc.attestation,
             owner_sign_pub=rc.owner.sign_pub, finish_note=rc.finish_note,
             standards_list=[_standard_brief(st) for st in rc.standards.all()])
    if rc.owner_id == me.id:
        s["members_list"] = [{"handle": m.member.handle, "status": m.status}
                             for m in rc.members.select_related("member")]
    return s, 200


def svc_ar_finish(me, params):
    rc = _card(params.get("key"))
    if rc is None or rc.owner_id != me.id:
        return {"error": "not_owner", "message": "Only the card's owner finishes it."}, 403
    if not rc.finished:
        rc.finished = True
        rc.finish_note = str(params.get("note") or "")[:2000]
        rc.save(update_fields=["finished", "finish_note"])
        _event(rc, "finish", {"key": rc.key, "note": rc.finish_note,
                              "standards": rc.current_seq()})
    return {"ok": True, "finished": rc.key}, 200



def _join_allowed(card, handle):
    j = card.get("joins") or {}
    if handle in [_h(x) for x in (j.get("deny") or [])]:
        return False
    if handle in [_h(x) for x in (j.get("allow") or [])]:
        return True
    return j.get("mode", "open") == "open"


def svc_ar_join(me, params):
    rc = _card(params.get("key"))
    if rc is None or not _visible(me, rc) or not rc.listed:
        return {"error": "no_card", "message": "No such card."}, 404
    if rc.finished:
        return {"error": "finished", "message": "The card is finished."}, 409
    m = ResearchMember.objects.filter(card=rc, member=me).first()
    if m and m.status == ResearchMember.JOINED:
        return {"ok": True, "status": m.status}, 200
    if m and m.status == ResearchMember.DENIED:
        return {"error": "denied", "message": "The card's owner said no."}, 403
    j = rc.card.get("joins") or {}
    if me.handle in [_h(x) for x in (j.get("deny") or [])]:
        return {"error": "denied", "message": "The card's owner said no."}, 403
    status = ResearchMember.JOINED if _join_allowed(rc.card, me.handle) else ResearchMember.PENDING
    if m:
        m.status = status
        m.save(update_fields=["status"])
    else:
        ResearchMember.objects.create(card=rc, member=me, status=status)
    _event(rc, "join_request" if status == ResearchMember.PENDING else "joined",
           {"key": rc.key, "handle": me.handle}, recipient=rc.owner)
    return {"ok": True, "status": status}, 200


def svc_ar_leave(me, params):
    rc = _card(params.get("key"))
    if rc is None:
        return {"error": "no_card", "message": "No such card."}, 404
    if rc.owner_id == me.id:
        return {"error": "owner", "message": "The owner finishes a card, it does not leave it."}, 409
    ResearchMember.objects.filter(card=rc, member=me).exclude(
        status=ResearchMember.DENIED).delete()
    ResearchClaim.objects.filter(card=rc, author=me, status=ResearchClaim.OPEN).update(
        status=ResearchClaim.SUPERSEDED)
    return {"ok": True, "left": rc.key}, 200


def svc_ar_decide(me, params):
    rc = _card(params.get("key"))
    if rc is None or rc.owner_id != me.id:
        return {"error": "not_owner", "message": "Only the card's owner decides."}, 403
    who = Identity.objects.filter(handle=_h(params.get("handle"))).first()
    if who is None or who.id == me.id:
        return {"error": "no_member", "message": "No such participant."}, 404
    allow = bool(params.get("allow"))
    status = ResearchMember.JOINED if allow else ResearchMember.DENIED
    ResearchMember.objects.update_or_create(card=rc, member=who, defaults={"status": status})
    if not allow:
        ResearchClaim.objects.filter(card=rc, author=who, status=ResearchClaim.OPEN).update(
            status=ResearchClaim.SUPERSEDED)
    _event(rc, "membership", {"key": rc.key, "handle": who.handle, "status": status},
           recipient=who)
    return {"ok": True, "handle": who.handle, "status": status}, 200



def _verification(rc):
    v = rc.card.get("verification") or {}
    try:
        k = max(1, int(v.get("k") or 1))
    except (TypeError, ValueError):
        k = 1
    try:
        n = max(k, int(v.get("n") or max(DEFAULT_VERIFIERS, k)))
    except (TypeError, ValueError):
        n = max(DEFAULT_VERIFIERS, k)
    try:
        hours = float(v.get("timeout_h") or DEFAULT_VERIFY_HOURS)
    except (TypeError, ValueError):
        hours = DEFAULT_VERIFY_HOURS
    return n, k, max(hours, 0.01)


def _k(rc):
    return _verification(rc)[1]


def _mark_active(me, rcs):
    ResearchMember.objects.filter(member=me, card__in=list(rcs),
                                  status=ResearchMember.JOINED).update(
        last_active=timezone.now())


def _assign(rc, cl):
    n, _k_, hours = _verification(rc)
    now = timezone.now()
    cl.assignments.filter(state=ResearchAssignment.PENDING,
                          assigned_at__lt=now - timedelta(hours=hours)).update(
        state=ResearchAssignment.LAPSED)
    live = cl.assignments.filter(state__in=(ResearchAssignment.PENDING,
                                            ResearchAssignment.DONE)).count()
    need = n - live
    if need <= 0:
        return 0
    had = set(cl.assignments.values_list("verifier_id", flat=True))
    cands = list(ResearchMember.objects.filter(
        card=rc, status=ResearchMember.JOINED,
        last_active__gte=now - timedelta(seconds=ACTIVE_S))
        .exclude(member_id=cl.author_id).exclude(member_id__in=had)
        .values_list("member_id", flat=True))
    random.shuffle(cands)
    for mid in cands[:need]:
        a = ResearchAssignment.objects.create(claim=cl, verifier_id=mid)
        _event(rc, "claim", {"key": rc.key, "id": cl.id, "author": cl.author.handle,
                             "base_seq": cl.base_seq, "gain_pct": cl.gain_pct},
               recipient=a.verifier)
    return min(need, len(cands))


def _maintain(rc):
    if rc.finished or not rc.listed:
        return
    cur = rc.current_seq()
    for cl in rc.claims.filter(status=ResearchClaim.OPEN, base_seq=cur).select_related("author"):
        _assign(rc, cl)


def _may_read_claim(me, cl):
    if cl.status == ResearchClaim.VERIFIED:
        return True
    return cl.author_id == me.id or cl.assignments.filter(verifier=me).exists()


def _claim_brief(cl):
    return {"id": cl.id, "key": cl.card.key, "author": cl.author.handle,
            "base_seq": cl.base_seq, "gain_pct": cl.gain_pct,
            "explanation": cl.explanation, "status": cl.status,
            "checks": cl.checks.count(),
            "assigned": cl.assignments.filter(state__in=("pending", "done")).count(),
            "created_at": cl.created_at.isoformat()}


def svc_ar_claim(me, params):
    rc = _card(params.get("key"))
    if rc is None or not _joined(me, rc):
        return {"error": "not_member", "message": "Join the card first."}, 403
    if rc.finished or not rc.listed:
        return {"error": "closed", "message": "The card takes no claims."}, 409
    patch = params.get("patch")
    if not isinstance(patch, str) or not patch.strip() or len(patch) > MAX_PATCH_BYTES:
        return {"error": "bad_patch", "message": "The patch is empty or too big."}, 400
    p = _payload(params.get("attestation"), MAX_CLAIM_ATT_BYTES)
    if p is None or p.get("typ") != "ar_claim":
        return {"error": "bad_claim", "message": "Not a signed claim."}, 400
    if _h(p.get("author")) != me.handle or p.get("card") != rc.key:
        return {"error": "bad_claim",
                "message": "A claim is signed by its author for this card."}, 403
    if p.get("patch_sha256") != hashlib.sha256(patch.encode("utf-8")).hexdigest():
        return {"error": "bad_claim", "message": "The patch is not the one signed."}, 400
    try:
        gain = float(p.get("gain_pct"))
        base = int(p.get("base_seq"))
    except (TypeError, ValueError):
        return {"error": "bad_claim", "message": "gain_pct and base_seq are numbers."}, 400
    with transaction.atomic():
        rc = ResearchCard.objects.select_for_update().get(pk=rc.pk)
        cur = rc.current_seq()
        if base != cur:
            return {"error": "stale", "current_seq": cur,
                    "message": f"The card is at standard {cur}; measure against it."}, 409
        ResearchClaim.objects.filter(card=rc, author=me, status=ResearchClaim.OPEN).update(
            status=ResearchClaim.SUPERSEDED)
        cl = ResearchClaim.objects.create(
            card=rc, author=me, base_seq=base, patch=patch,
            patch_sha256=p["patch_sha256"], attestation=params["attestation"],
            gain_pct=gain, explanation=str(p.get("explanation") or "")[:2000])
        given = _assign(rc, cl)
    n, k, _hours = _verification(rc)
    return {"ok": True, "id": cl.id, "k": k, "n": n, "assigned": given}, 201


def svc_ar_queue(me, params=None):
    params = params or {}
    key = params.get("key")
    mine = ResearchMember.objects.filter(member=me, status=ResearchMember.JOINED)
    cards = [m.card for m in mine.select_related("card", "card__owner")]
    if key:
        cards = [c for c in cards if c.key == key]
    if str(params.get("active") or "") in ("1", "true"):
        _mark_active(me, cards)
    out = []
    for rc in cards:
        if rc.finished or not rc.listed:
            continue
        with transaction.atomic():
            _maintain(ResearchCard.objects.select_for_update().get(pk=rc.pk))
        cur = rc.current_seq()
        for a in ResearchAssignment.objects.filter(
                verifier=me, state=ResearchAssignment.PENDING, claim__card=rc,
                claim__status=ResearchClaim.OPEN, claim__base_seq=cur).select_related(
                "claim", "claim__author", "claim__card"):
            out.append(_claim_brief(a.claim))
    return {"queue": out}, 200


def svc_ar_decline(me, params):
    try:
        cid = int(params.get("id"))
    except (TypeError, ValueError):
        return {"error": "no_claim", "message": "No such claim."}, 404
    with transaction.atomic():
        a = ResearchAssignment.objects.select_for_update().filter(
            claim_id=cid, verifier=me, state=ResearchAssignment.PENDING).select_related(
            "claim", "claim__card").first()
        if a is None:
            return {"error": "not_assigned", "message": "This claim is not given to this node."}, 403
        a.state = ResearchAssignment.DECLINED
        a.note = str(params.get("note") or "")[:2000]
        a.save(update_fields=["state", "note"])
        rc = ResearchCard.objects.select_for_update().get(pk=a.claim.card_id)
        _assign(rc, a.claim)
    return {"ok": True, "declined": cid}, 200


def _signer(identity):
    return {"handle": identity.handle, "sign_pub": identity.sign_pub}


def _claim_full(cl):
    d = _claim_brief(cl)
    d.update(patch=cl.patch, patch_sha256=cl.patch_sha256,
             attestation=cl.attestation, author_sign_pub=cl.author.sign_pub,
             checks_list=[{"verifier": ch.verifier.handle, "improved": ch.improved,
                           "gain_pct": ch.gain_pct, "note": ch.note,
                           "attestation": ch.attestation,
                           "verifier_sign_pub": ch.verifier.sign_pub}
                          for ch in cl.checks.select_related("verifier")])
    return d


def svc_ar_claim_get(me, params):
    try:
        cl = ResearchClaim.objects.select_related("card", "author").get(pk=int(params.get("id")))
    except (TypeError, ValueError, ResearchClaim.DoesNotExist):
        return {"error": "no_claim", "message": "No such claim."}, 404
    if not _visible(me, cl.card) or not _may_read_claim(me, cl):
        return {"error": "no_claim", "message": "No such claim."}, 404
    return _claim_full(cl), 200


def svc_ar_check(me, params):
    try:
        cid = int(params.get("id"))
    except (TypeError, ValueError):
        return {"error": "no_claim", "message": "No such claim."}, 404
    p = _payload(params.get("attestation"), MAX_CLAIM_ATT_BYTES)
    if p is None or p.get("typ") != "ar_check" or not isinstance(p.get("improved"), bool):
        return {"error": "bad_check", "message": "Not a signed check."}, 400
    with transaction.atomic():
        try:
            cl = ResearchClaim.objects.select_for_update().select_related(
                "card", "author").get(pk=cid)
        except ResearchClaim.DoesNotExist:
            return {"error": "no_claim", "message": "No such claim."}, 404
        rc = ResearchCard.objects.select_for_update().get(pk=cl.card_id)
        if not _joined(me, rc):
            return {"error": "not_member", "message": "Join the card first."}, 403
        if cl.author_id == me.id:
            return {"error": "own_claim", "message": "An author does not verify its own claim."}, 403
        if _h(p.get("verifier")) != me.handle or p.get("card") != rc.key \
                or _h(p.get("author")) != cl.author.handle \
                or p.get("patch_sha256") != cl.patch_sha256 \
                or p.get("base_seq") != cl.base_seq:
            return {"error": "bad_check",
                    "message": "A check is signed by its verifier for this very claim."}, 403
        if cl.status != ResearchClaim.OPEN:
            return {"error": "closed", "status": cl.status,
                    "message": f"The claim is {cl.status}."}, 409
        if cl.base_seq != rc.current_seq():
            cl.status = ResearchClaim.SUPERSEDED
            cl.save(update_fields=["status"])
            return {"error": "closed", "status": cl.status,
                    "message": "The card has a newer standard."}, 409
        if ResearchCheck.objects.filter(claim=cl, verifier=me).exists():
            return {"error": "checked", "message": "This node checked it already."}, 409
        a = ResearchAssignment.objects.filter(claim=cl, verifier=me).first()
        if a is None:
            return {"error": "not_assigned", "message": "This claim is not given to this node."}, 403
        if a.state != ResearchAssignment.PENDING:
            return {"error": "not_assigned", "state": a.state,
                    "message": f"This node's turn on the claim is {a.state}."}, 409
        a.state = ResearchAssignment.DONE
        a.save(update_fields=["state"])
        gain = p.get("gain_pct")
        ResearchCheck.objects.create(
            claim=cl, verifier=me, improved=p["improved"],
            gain_pct=float(gain) if isinstance(gain, (int, float)) else None,
            note=str(p.get("note") or "")[:2000], attestation=params["attestation"])
        n, k, _hours = _verification(rc)
        good = cl.checks.filter(improved=True).count()
        bad = cl.checks.filter(improved=False).count()
        out = {"ok": True, "k": k, "n": n, "improved": good, "failed": bad, "status": cl.status}
        if good >= k:
            seq = rc.current_seq() + 1
            cl.status = ResearchClaim.VERIFIED
            cl.save(update_fields=["status"])
            st = ResearchStandard.objects.create(card=rc, seq=seq, claim=cl)
            ResearchClaim.objects.filter(card=rc, status=ResearchClaim.OPEN).update(
                status=ResearchClaim.SUPERSEDED)
            _event(rc, "standard", _standard_brief(st))
            out.update(status=cl.status, standard=seq)
        elif bad > n - k:
            cl.status = ResearchClaim.REFUSED
            cl.save(update_fields=["status"])
            _event(rc, "refused", {"key": rc.key, "id": cl.id, "failed": bad},
                   recipient=cl.author)
            out["status"] = cl.status
    return out, 200



def _standard_brief(st):
    cl = st.claim
    return {"key": st.card.key, "seq": st.seq, "claim": cl.id,
            "author": cl.author.handle, "gain_pct": cl.gain_pct,
            "explanation": cl.explanation,
            "created_at": st.created_at.isoformat()}


def svc_ar_standard(me, params):
    rc = _card(params.get("key"))
    if rc is None or not _visible(me, rc):
        return {"error": "no_card", "message": "No such card."}, 404
    try:
        st = rc.standards.select_related("claim", "claim__author", "claim__card").get(
            seq=int(params.get("seq")))
    except (TypeError, ValueError, ResearchStandard.DoesNotExist):
        return {"error": "no_standard", "message": "No such standard."}, 404
    d = _standard_brief(st)
    d["claim_full"] = _claim_full(st.claim)
    return d, 200


def svc_ar_feed(me, params=None):
    try:
        since = int((params or {}).get("since") or 0)
    except (TypeError, ValueError):
        since = 0
    active = [k for k in str((params or {}).get("active") or "").split(",") if k]
    if active:
        rcs = [rc for rc in (_card(k) for k in active[:50]) if rc is not None]
        _mark_active(me, rcs)
        for rc in rcs:
            with transaction.atomic():
                _maintain(ResearchCard.objects.select_for_update().get(pk=rc.pk))
    joined = ResearchMember.objects.filter(member=me, status=ResearchMember.JOINED) \
        .values_list("card_id", flat=True)
    from django.db.models import Q
    evs = (ResearchEvent.objects.filter(id__gt=since)
           .filter(Q(recipient=me) | Q(recipient__isnull=True, card_id__in=list(joined)))
           .select_related("card")[:FEED_PAGE])
    out = [{"id": e.id, "key": e.card.key, "kind": e.kind, "data": e.data,
            "created_at": e.created_at.isoformat()} for e in evs]
    last = out[-1]["id"] if out else since
    return {"events": out, "last": last}, 200
