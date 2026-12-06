"""Resumable removal of one resident's data, followed by their login account.

The private deletion marker blocks writes before membership is removed. Its house
list survives partial failures; object deletion precedes metadata deletion so a
retry can find every remaining file. Other residents' records are edited in small
transactions, avoiding Firestore's transaction write limit.
"""
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException

CLOSING_TIMEOUT = timedelta(minutes=10)


def require_active(store, uid):
    if store.get(f"account_deletions/{uid}"):
        raise HTTPException(409, "Account deletion in progress; retry deletion")


def member_houses(store, uid, page=100):
    """Every house uid lives in, read through the member_ids index (never a full scan)."""
    houses, before = [], None
    while True:
        batch = store.list("houses", limit=page, before=before, member=uid)
        houses += batch
        if len(batch) < page:
            return houses
        before = batch[-1]["id"]


MAX_HOUSES = 10  # houses one resident can live in at once


def require_room(store, uid):
    """Houses are not free to make: one account cannot grow every house-wide job without end.
    A quick early refusal; returns the house ids that seed user_houses/{uid} if it is missing."""
    ids = [h["id"] for h in member_houses(store, uid, page=MAX_HOUSES + 1)]
    if len(ids) >= MAX_HOUSES:
        raise HTTPException(409, f"You can live in up to {MAX_HOUSES} houses")
    return ids


def read_rooms(tx, uid, seed=()):
    """The houses uid lives in, read inside the transaction (call before any write)."""
    record = tx.get(f"user_houses/{uid}")
    return list(record["ids"]) if record else list(seed)


def take_room(tx, uid, house_id, ids):
    """Count the new house inside the same transaction that adds the membership."""
    ids = [i for i in ids if i != house_id]
    if len(ids) >= MAX_HOUSES:
        raise HTTPException(409, f"You can live in up to {MAX_HOUSES} houses")
    tx.set(f"user_houses/{uid}", {"ids": [*ids, house_id]})


def release_room(tx, uid, house_id, record):
    """Forget house_id. A missing record stays missing (it is seeded later from the full index)."""
    if record:
        tx.set(f"user_houses/{uid}", {"ids": [i for i in record["ids"] if i != house_id]})


def sweep_owned_media(store, media, uid, house_id):
    """Media of uid that arrived in house_id after its cleanup scan (e.g. a late shared copy)."""
    for path, meta in store.scan(f"houses/{house_id}/media"):
        if meta.get("owner_id") == uid:
            media.delete(meta["object_name"])
            store.atomic(lambda tx, path=path: tx.delete(path))


def remove_from_house(store, media, uid, house_id, empty):
    """Remove one resident's records, photos and voices from a house (everything when empty)."""
    root = f"houses/{house_id}"
    removed_posts = {path.split('/')[-1] for path, p in store.scan(root + '/posts') if empty or p['user_id'] == uid}
    removed_moments = {path.split('/')[-1] for path, p in store.scan(root + '/moments') if empty or p['user_id'] == uid}
    for collection in ('darupoyo_records', 'darupoyo_requests'):
        for path, value in store.scan(root + '/' + collection):
            if empty or value.get('user_id') == uid:
                store.atomic(lambda tx, path=path: tx.delete(path))
    # Mark ownership on new request records; older records can be resolved
    # from their referenced post before it is deleted.
    for collection, field, removed in [('requests', 'post_id', removed_posts), ('moment_requests', 'id', removed_moments)]:
        for path, value in store.scan(root + '/' + collection):
            if empty or value.get('user_id') == uid or value.get(field) in removed:
                store.atomic(lambda tx, path=path: tx.delete(path))
    for collection in ('posts', 'moments', 'darupoyo_records', 'days'):
        for path, _ in store.scan(root + '/' + collection):
            def scrub(tx):
                value = tx.get(path)
                if not value:
                    return
                if empty or value.get('user_id') == uid:
                    tx.delete(path)
                    return
                if collection == 'days':
                    for key in ('goals', 'completed', 'activity', 'darupoyo_shared'):
                        value.get(key, {}).pop(uid, None)
                    value['poses'] = {k: p for k, p in value.get('poses', {}).items() if p['user_id'] != uid}
                    for latest in value.get('latest', {}).values():
                        latest.pop(uid, None)
                    value['recent'] = [p for p in value.get('recent', []) if p['user_id'] != uid]
                    for recent in value['recent']:
                        recent['sync_with'] = [m for m in recent.get('sync_with', []) if m != uid]
                else:
                    value.get('reactions', {}).pop(uid, None)
                    if 'comments' in value:
                        value['comments'] = [c for c in value['comments'] if c['user_id'] != uid]
                    if 'sync_with' in value or collection != 'darupoyo_records':
                        value['sync_with'] = [m for m in value.get('sync_with', []) if m != uid]
                    # A copied pose remains the other user's own photo.
                    if value.get('pose_template_post_id') and (value['pose_template_post_id'] in removed_posts or not tx.get(root + '/posts/' + value['pose_template_post_id'])):
                        value['pose_template_post_id'] = None
                tx.set(path, value)
            store.atomic(scrub)
    for path, meta in store.scan(root + '/media'):
        if empty or meta['owner_id'] == uid:
            media.delete(meta['object_name'])
            store.atomic(lambda tx, path=path: tx.delete(path))
    # Only this house's invites (an indexed query), never the whole collection.
    while True:
        batch = store.find('invites', limit=200, house_id=house_id) if empty else \
            store.find('invites', limit=200, house_id=house_id, created_by=uid)
        ids = [invite['id'] for invite in batch if invite.get('id')]  # older invites just expire
        for code in ids:
            store.atomic(lambda tx, code=code: tx.delete(f'invites/{code}'))
        if len(batch) < 200 or not ids:
            break


def leave_house(store, media, uid, house_id, *, only_if_alone=False):
    """Move out of one house: the resident's own records go, the others' stay.

    The last resident takes the whole house with them. The cleanup runs while the resident
    still lives there, so a failed attempt can simply be retried; moving out comes last.
    With only_if_alone, refuse while other residents live there (ハウスを削除).
    """
    from .domain import require_member

    root = f"houses/{house_id}"
    require_active(store, uid)
    require_member(store, house_id, uid)
    attempt = uuid4().hex

    def decide(tx):
        # Decide "last resident" inside a transaction and close the house to new
        # joins at the same time, so nobody can move in while everything is wiped.
        house = tx.get(root)
        if not house or uid not in house["member_ids"]:
            raise HTTPException(404, "House not found")
        alone = house["member_ids"] == [uid]
        if only_if_alone and not alone:
            raise HTTPException(409, "Other residents still live in this house")
        if alone:
            held = house.get("closing")
            if isinstance(held, dict) and held.get("by") != attempt and \
                    datetime.fromisoformat(held["at"]) > datetime.now(UTC) - CLOSING_TIMEOUT:
                raise HTTPException(409, "This house is already being deleted; try again shortly")
            # Each attempt owns its fence; a stale one (crashed attempt) can be taken over.
            house["closing"] = {"by": attempt, "at": datetime.now(UTC).isoformat()}
            tx.set(root, house)
        return alone
    alone = store.atomic(decide)
    try:
        remove_from_house(store, media, uid, house_id, alone)
    except Exception:
        if alone:  # a failed cleanup must not leave the house closed to new residents
            def reopen(tx):
                house = tx.get(root)
                held = house.get("closing") if house else None
                if isinstance(held, dict) and held.get("by") == attempt:  # only our own fence
                    house.pop("closing")
                    tx.set(root, house)
            store.atomic(reopen)
        raise
    def move_out(tx):
        current = tx.get(root)
        rooms = tx.get(f"user_houses/{uid}")
        release_room(tx, uid, house_id, rooms)
        if not current:
            return
        current['member_ids'] = [m for m in current['member_ids'] if m != uid]
        current['members'].pop(uid, None)
        if not current['member_ids']:
            tx.delete(root)
            return
        if current.get('owner_id') == uid:
            current['owner_id'] = current['member_ids'][0]
        tx.set(root, current)
    store.atomic(move_out)
    if not alone:
        # Writes that passed the membership check just before move_out can still land.
        sweep_owned_media(store, media, uid, house_id)


def delete_account(store, media, uid, delete_login):
    marker = f"account_deletions/{uid}"
    def begin(tx):
        job = tx.get(marker)
        if not job:
            job = {"houses": None}
            tx.set(marker, job)
        return job
    job = store.atomic(begin)
    if job["houses"] is None:
        # No new house/join can commit after the marker was written.
        job["houses"] = [h['id'] for h in member_houses(store, uid)]
        def remember(tx):
            current = tx.get(marker) or {"houses": None}
            if current["houses"] is None:
                current = job
                tx.set(marker, current)
            return current
        job = store.atomic(remember)

    for house_id in job["houses"]:
        root = f"houses/{house_id}"
        def detach(tx):
            house = tx.get(root)
            rooms = tx.get(f"user_houses/{uid}")
            release_room(tx, uid, house_id, rooms)
            if not house:
                return True
            house['member_ids'] = [m for m in house['member_ids'] if m != uid]
            house['members'].pop(uid, None)
            if house.get('owner_id') == uid:
                house['owner_id'] = next(iter(house['member_ids']), None)
            # Keep an empty house inaccessible until all its children are gone.
            tx.set(root, house)
            return not house['member_ids']
        empty = store.atomic(detach)
        remove_from_house(store, media, uid, house_id, empty)
        if empty:
            store.atomic(lambda tx: tx.delete(root))
    import hashlib
    for token in (store.get(f'notify/{uid}') or {}).get('tokens', []):
        index = f"notify_tokens/{hashlib.sha256(token.encode()).hexdigest()}"
        store.atomic(lambda tx, index=index: tx.delete(index) if (tx.get(index) or {}).get('uid') == uid else None)
    store.atomic(lambda tx: tx.delete(f'notify/{uid}'))
    store.atomic(lambda tx: tx.delete(f'llm_usage/{uid}'))
    store.atomic(lambda tx: tx.delete(f'user_houses/{uid}'))
    store.atomic(lambda tx: tx.delete(f'upload_usage/{uid}'))
    # Do not remove login credentials until data cleanup succeeds, so the user
    # can authenticate a retry after any storage/API failure.
    delete_login(uid)
    # Keep only a completion fence, with no house IDs or user content. Requests
    # authenticated before deletion may still be in flight; removing the fence
    # would let them recreate a house or notification registration afterwards.
    store.atomic(lambda tx: tx.set(marker, {"houses": [], "complete": True}))


DRAFT_TTL = timedelta(days=1)
_REFERENCES = (("posts", ("media_id", "voice_media_id", "finished_voice_media_id")),
               ("moments", ("media_id",)), ("darupoyo_records", ("media_id",)))


def sweep_drafts(store, media, uid, house_id, now=None):
    """Delete uid's uploads in house_id that nothing uses once they are older than DRAFT_TTL,
    so unused uploads cannot pile up in storage. Ones still in use are marked kept and leave
    the query, so they never block older drafts behind them."""
    root = f"houses/{house_id}"
    cutoff = ((now or datetime.now(UTC)) - DRAFT_TTL).isoformat()
    avatar = ((store.get(root) or {}).get("members", {}).get(uid) or {}).get("avatar_media_id")
    for meta in store.find(f"{root}/media", limit=20, below=("created_at", cutoff), owner_id=uid, kept=False):
        path = f"{root}/media/{meta['id']}"
        if meta["id"] == avatar or any(store.find(f"{root}/{collection}", limit=1, **{field: meta["id"]})
                                       for collection, fields in _REFERENCES for field in fields):
            def keep(tx, path=path):
                current = tx.get(path)
                if current:
                    tx.set(path, {**current, "kept": True})
            store.atomic(keep)
            continue
        media.delete(meta["object_name"])
        store.atomic(lambda tx, path=path: tx.delete(path))
