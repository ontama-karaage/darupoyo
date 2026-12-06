"""Regression tests for the run-2 security audit: lifecycle races and per-tenant scans."""

from fastapi.testclient import TestClient

from src.app.accounts import delete_account
from src.app.main import create_app
from tests.test_api import LOCAL, auth, house, sound, upload
from tests.test_sharing import homes
from tests.test_social import meal


def test_nobody_can_move_in_while_the_last_resident_deletes_the_house():
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        base = f"/api/houses/{h}"
        code = c.post(base + "/invites", headers=auth()).json()["token"]
        store = c.app.state.store
        real_scan, seen = store.scan, []

        def scan(collection):
            if not seen:  # bob tries to move in after the "last resident" decision
                seen.append(1)
                joined = c.post("/api/join", headers=auth("bob"), json={"token": code, "display_name": "bob"})
                seen.append(joined.status_code)
            return real_scan(collection)

        store.scan = scan
        assert c.delete(base, headers=auth()).status_code == 204
        store.scan = real_scan
        assert seen[1] == 404  # the closing house refused the join
        assert store.get(f"houses/{h}") is None
        assert c.get("/api/houses", headers=auth("bob")).json()["items"] == []


def test_a_failed_house_deletion_reopens_the_house():
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        media = c.app.state.media
        upload(c, h)
        real_delete = media.delete
        media.delete = lambda name: (_ for _ in ()).throw(RuntimeError("storage down"))
        try:
            c.delete(f"/api/houses/{h}", headers=auth())
        except RuntimeError:
            pass
        media.delete = real_delete
        assert not c.app.state.store.get(f"houses/{h}").get("closing")


def test_a_closing_house_can_still_be_deleted_on_retry():
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        store = c.app.state.store
        store.atomic(lambda tx: tx.set(f"houses/{h}", {**tx.get(f"houses/{h}"), "closing": True}))
        assert c.delete(f"/api/houses/{h}", headers=auth()).status_code == 204
        assert store.get(f"houses/{h}") is None


def _owned_media(store, h, uid):
    return [m for _, m in store.scan(f"houses/{h}/media") if m["owner_id"] == uid]


def test_a_shared_copy_cannot_outlive_account_deletion():
    with TestClient(create_app(LOCAL)) as c:
        a, b = homes(c)
        store, media = c.app.state.store, c.app.state.media
        photo = upload(c, a)
        real_put, done = media.put, []

        def put(name, data, content_type):
            real_put(name, data, content_type)
            if name.startswith(f"houses/{b}/") and not done:
                done.append(1)  # alice deletes her account from another device right now
                delete_account(store, media, "alice", lambda uid: None)

        media.put = put
        r = c.post(f"/api/houses/{a}/completions", headers=auth(), json={**meal(photo), "share_to": [b]})
        media.put = real_put
        assert r.status_code == 409
        assert _owned_media(store, b, "alice") == []
        assert not [n for n in media.memory if n.startswith(f"houses/{b}/")]


def test_a_shared_copy_cannot_outlive_leaving_the_house():
    with TestClient(create_app(LOCAL)) as c:
        a, b = homes(c)
        store = c.app.state.store
        photo = upload(c, a)
        real_get, done = store.get, []

        def get(path):
            if path.startswith(f"houses/{b}/media/") and not done:
                done.append(1)  # alice leaves b while her shared post is being copied there
                assert c.post(f"/api/houses/{b}/leave", headers=auth()).status_code == 204
            return real_get(path)

        store.get = get
        r = c.post(f"/api/houses/{a}/completions", headers=auth(), json={**meal(photo), "share_to": [b]})
        store.get = real_get
        assert r.status_code == 404
        assert _owned_media(store, b, "alice") == []


def test_many_extra_houses_do_not_push_anyone_out_of_the_evening_nudge():
    with TestClient(create_app(LOCAL)) as c:
        store = c.app.state.store
        for i in range(3):
            uid = f"victim{i}"
            c.post("/api/houses", headers=auth(uid), json={"name": "家", "display_name": uid})
            c.put("/api/notifications", headers=auth(uid), json={"token": f"token-{uid}-0123456789abcdef"})
        for i in range(1200):  # one user's empty houses, more than one page
            store.set(f"houses/zz{i:05d}", {"id": f"zz{i:05d}", "name": "m", "member_ids": ["mallory"], "members": {}})
        sent = c.app.state.notify.sent
        sent.clear()
        assert c.post("/api/tasks/evening").status_code == 200
        assert {m["uid"] for m in sent} >= {"victim0", "victim1", "victim2"}


def test_history_reads_only_the_members_own_houses():
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        c.post(f"/api/houses/{h}/completions", headers=auth(), json=sound())
        store = c.app.state.store
        for i in range(50):
            store.set(f"houses/x{i:03d}", {"id": f"x{i:03d}", "name": "m", "member_ids": ["mallory"], "members": {}})
        real_scan, scanned = store.scan, []
        store.scan = lambda collection: scanned.append(collection) or real_scan(collection)
        r = c.get(f"/api/houses/{h}/members/alice/history", headers=auth())
        store.scan = real_scan
        assert r.status_code == 200
        assert "houses" not in scanned


def test_a_device_token_follows_only_the_account_that_registered_it_last():
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        code = c.post(f"/api/houses/{h}/invites", headers=auth()).json()["token"]
        for uid in ("bob", "carol"):
            c.post("/api/join", headers=auth(uid), json={"token": code, "display_name": uid})
        token = "shared-device-token-0123456789"
        c.put("/api/notifications", headers=auth("bob"), json={"token": token})
        # bob signs out without unregistering; carol signs in on the same device
        c.put("/api/notifications", headers=auth("carol"), json={"token": token})
        store, sent = c.app.state.store, c.app.state.notify.sent
        assert token not in store.get("notify/bob")["tokens"]
        assert store.get("notify/carol")["tokens"] == [token]
        sent.clear()
        c.post(f"/api/houses/{h}/completions", headers=auth(), json=sound())
        assert [m["uid"] for m in sent if token in m["tokens"]] == ["carol"]
        # turning it off as carol releases it
        c.put("/api/notifications", headers=auth("carol"), json={"token": token, "enabled": False})
        assert store.get("notify/carol")["tokens"] == []


def _raw_post(app, path, chunks, headers):
    """Send one request straight to the ASGI app and count how much body it read."""
    import asyncio

    read, out = [0], {}

    async def run():
        queue = list(chunks)

        async def receive():
            if queue:
                chunk = queue.pop(0)
                if chunk is None:
                    await asyncio.sleep(3600)  # the client stops sending
                read[0] += len(chunk)
                return {"type": "http.request", "body": chunk, "more_body": bool(queue)}
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                out["status"] = message["status"]

        scope = {"type": "http", "method": "POST", "path": path, "raw_path": path.encode(), "query_string": b"",
                 "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()], "scheme": "http",
                 "server": ("test", 80), "client": ("test", 1), "http_version": "1.1", "root_path": ""}
        await app(scope, receive, send)

    asyncio.run(run())
    return out["status"], read[0]


def test_strangers_cannot_make_the_server_read_big_or_slow_bodies(monkeypatch):
    from src.app import main as main_module
    with TestClient(create_app(LOCAL)) as c:
        app = c.app
        chunk = b"x" * 65536
        path = "/api/houses/00000000-0000-0000-0000-000000000000/media"
        # no token or a made-up token: refused before reading anything
        assert _raw_post(app, path, [chunk] * 80, {}) == (401, 0)
        assert _raw_post(app, path, [chunk] * 80, {"authorization": "Bearer junk"}) == (401, 0)
        # paths that only look like uploads keep the small limit
        assert _raw_post(app, "/api/nope/media", [chunk] * 80, {"authorization": "Bearer dev:alice"})[0] == 413
        # declared too big: refused before reading
        status, read = _raw_post(app, path, [chunk], {"authorization": "Bearer dev:alice", "content-length": str(6 << 20)})
        assert (status, read) == (413, 0)
        # a stranger's body is never read; a signed-in body that trickles in is cut off
        assert _raw_post(app, "/api/houses", [b"{", None], {"content-type": "application/json"}) == (401, 0)
        monkeypatch.setattr(main_module, "BODY_READ_SECONDS", 0.2)
        status, _ = _raw_post(app, "/api/houses", [b"{", None], {"content-type": "application/json", "authorization": "Bearer dev:alice"})
        assert status == 408


def test_model_lines_fall_back_once_the_daily_allowance_is_spent(monkeypatch):
    from types import SimpleNamespace

    from src.app import budget
    monkeypatch.setattr(budget, "DAILY_MODEL_CALLS", 2)
    with TestClient(create_app(LOCAL)) as c:
        calls = []

        class Counting:
            client = object()

            def generate(self, chore, gal="reiwa", context=None):
                calls.append(chore)
                return {"text": "えらい", "source": "gemini"}

            def close(self):
                pass

        c.app.state.praise = Counting()
        c.app.state.notify.praise = SimpleNamespace(client=None)
        h = house(c)
        sources = [c.post(f"/api/houses/{h}/completions", headers=auth(), json=sound()).json()["post"]["praise"]["source"]
                   for _ in range(3)]
        assert sources == ["gemini", "gemini", "fallback"] and len(calls) == 2
        # someone else in the service is not affected
        other = c.post("/api/houses", headers=auth("bob"), json={"name": "b", "display_name": "b"}).json()["id"]
        assert c.post(f"/api/houses/{other}/completions", headers=auth("bob"), json=sound()).json()["post"]["praise"]["source"] == "gemini"


def test_one_account_can_live_in_a_limited_number_of_houses():
    from src.app.accounts import MAX_HOUSES
    with TestClient(create_app(LOCAL)) as c:
        made = [c.post("/api/houses", headers=auth(), json={"name": "h", "display_name": "A"}).status_code for _ in range(MAX_HOUSES + 1)]
        assert made == [201] * MAX_HOUSES + [409]
        other = c.post("/api/houses", headers=auth("bob"), json={"name": "b", "display_name": "B"}).json()["id"]
        code = c.post(f"/api/houses/{other}/invites", headers=auth("bob")).json()["token"]
        assert c.post("/api/join", headers=auth(), json={"token": code, "display_name": "A"}).status_code == 409


def test_history_reads_only_the_members_own_posts():
    with TestClient(create_app(LOCAL)) as c:
        mine = house(c)
        other = c.post("/api/houses", headers=auth(), json={"name": "寮", "display_name": "A"}).json()["id"]
        code = c.post(f"/api/houses/{other}/invites", headers=auth()).json()["token"]
        c.post("/api/join", headers=auth("bob"), json={"token": code, "display_name": "bob"})
        for _ in range(5):
            c.post(f"/api/houses/{other}/completions", headers=auth("bob"), json=sound())
        c.post(f"/api/houses/{other}/completions", headers=auth(), json=sound())
        store = c.app.state.store
        real_scan, scanned = store.scan, []
        store.scan = lambda collection: scanned.append(collection) or real_scan(collection)
        items = c.get(f"/api/houses/{mine}/members/alice/history", headers=auth()).json()["items"]
        store.scan = real_scan
        assert len(items) == 1 and not [s for s in scanned if s.endswith("/posts")]


def test_turning_off_a_token_you_no_longer_own_leaves_the_owner_alone():
    with TestClient(create_app(LOCAL)) as c:
        token = "shared-device-token-0123456789"
        c.put("/api/notifications", headers=auth("bob"), json={"token": token})
        c.put("/api/notifications", headers=auth("carol"), json={"token": token})
        c.put("/api/notifications", headers=auth("bob"), json={"token": token, "enabled": False})
        assert c.app.state.store.get("notify/carol")["tokens"] == [token]


def test_parallel_creates_cannot_go_past_the_house_limit():
    from src.app.accounts import MAX_HOUSES
    with TestClient(create_app(LOCAL)) as c:
        for _ in range(MAX_HOUSES - 1):
            c.post("/api/houses", headers=auth("mallory"), json={"name": "h", "display_name": "M"})
        store, real_list, raced = c.app.state.store, c.app.state.store.list, []

        def racing_list(*args, **kwargs):
            result = real_list(*args, **kwargs)
            if kwargs.get("member") == "mallory" and not raced:
                raced.append("racing")  # one concurrent create lands after this count was read
                raced.append(c.post("/api/houses", headers=auth("mallory"), json={"name": "r", "display_name": "M"}).status_code)
            return result

        store.list = racing_list
        last = c.post("/api/houses", headers=auth("mallory"), json={"name": "x", "display_name": "M"}).status_code
        store.list = real_list
        houses = [h for _, h in store.scan("houses") if "mallory" in h["member_ids"]]
        assert len(houses) == MAX_HOUSES, (raced, last)


def test_leaving_frees_a_house_slot():
    from src.app.accounts import MAX_HOUSES
    with TestClient(create_app(LOCAL)) as c:
        ids = [c.post("/api/houses", headers=auth(), json={"name": "h", "display_name": "A"}).json()["id"] for _ in range(MAX_HOUSES)]
        assert c.post("/api/houses", headers=auth(), json={"name": "h", "display_name": "A"}).status_code == 409
        assert c.post(f"/api/houses/{ids[0]}/leave", headers=auth()).status_code == 204
        assert c.post("/api/houses", headers=auth(), json={"name": "h", "display_name": "A"}).status_code == 201


def test_an_older_account_without_a_house_list_cannot_go_past_the_limit_after_leaving():
    from src.app.accounts import MAX_HOUSES
    with TestClient(create_app(LOCAL)) as c:
        store = c.app.state.store
        old = [f"00000000-0000-0000-0000-00000000000{i}" for i in range(3)]
        for h in old:  # houses from before user_houses existed
            store.set(f"houses/{h}", {"id": h, "name": "o", "owner_id": "mallory", "member_ids": ["mallory"], "members": {"mallory": {"display_name": "M"}}})
        assert c.post(f"/api/houses/{old[0]}/leave", headers=auth("mallory")).status_code == 204
        assert store.get("user_houses/mallory") is None
        while len([h for _, h in store.scan("houses") if "mallory" in h["member_ids"]]) < MAX_HOUSES - 1:
            c.post("/api/houses", headers=auth("mallory"), json={"name": "h", "display_name": "M"})
        real_list, raced = store.list, []

        def racing_list(*args, **kwargs):
            result = real_list(*args, **kwargs)
            if kwargs.get("member") == "mallory" and not raced:
                raced.append("racing")
                raced.append(c.post("/api/houses", headers=auth("mallory"), json={"name": "r", "display_name": "M"}).status_code)
            return result

        store.list = racing_list
        c.post("/api/houses", headers=auth("mallory"), json={"name": "x", "display_name": "M"})
        store.list = real_list
        assert len([h for _, h in store.scan("houses") if "mallory" in h["member_ids"]]) == MAX_HOUSES



def test_a_second_deletion_attempt_cannot_reopen_the_first_ones_fence():
    from src.app import accounts
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        store, media = c.app.state.store, c.app.state.media
        code = c.post(f"/api/houses/{h}/invites", headers=auth()).json()["token"]
        real_remove, seen = accounts.remove_from_house, []

        def remove(*args, **kwargs):
            if not seen:  # attempt B is wiping; attempt A starts now and fails
                seen.append(1)
                try:
                    accounts.leave_house(store, media, "alice", h, only_if_alone=True)
                except Exception as failed:
                    seen.append(getattr(failed, "status_code", None))
                seen.append(c.post("/api/join", headers=auth("bob"), json={"token": code, "display_name": "bob"}).status_code)
            return real_remove(*args, **kwargs)

        accounts.remove_from_house = remove
        try:
            accounts.leave_house(store, media, "alice", h, only_if_alone=True)
        finally:
            accounts.remove_from_house = real_remove
        assert seen[1] == 409 and seen[2] == 404  # A refused, the house stayed closed to bob
        assert store.get(f"houses/{h}") is None


def test_unused_uploads_are_cleared_after_a_day_and_uploads_are_limited(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from src.app import budget
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        store = c.app.state.store
        draft = upload(c, h)
        used = upload(c, h, "meal")
        c.post(f"/api/houses/{h}/completions", headers=auth(), json={**sound(), "chore": "meal", "method": "photo", "media_id": used})
        old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        for mid in (draft, used):
            store.atomic(lambda tx, mid=mid: tx.set(f"houses/{h}/media/{mid}", {**tx.get(f"houses/{h}/media/{mid}"), "created_at": old}))
        upload(c, h)  # the next upload sweeps old unused drafts
        assert store.get(f"houses/{h}/media/{draft}") is None
        assert store.get(f"houses/{h}/media/{used}") is not None
        monkeypatch.setattr(budget, "DAILY_UPLOADS", 3)
        r = c.post(f"/api/houses/{h}/media?kind=meal", headers=auth(), content=b"x")
        assert r.status_code == 429



def test_old_drafts_behind_kept_media_are_still_swept_and_copies_count():
    from datetime import UTC, datetime, timedelta

    from src.app import budget
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        store = c.app.state.store
        old = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        kept = []
        for _ in range(25):  # used photos that sort before the drafts
            mid = upload(c, h, "meal")
            c.post(f"/api/houses/{h}/completions", headers=auth(), json={**sound(), "chore": "meal", "method": "photo", "media_id": mid})
            kept.append(mid)
        drafts = [upload(c, h) for _ in range(3)]
        for i, mid in enumerate(kept + drafts):
            stamp = (datetime.now(UTC) - timedelta(days=3, minutes=100 - i)).isoformat() if mid in kept else old
            store.atomic(lambda tx, mid=mid, stamp=stamp: tx.set(f"houses/{h}/media/{mid}", {**tx.get(f"houses/{h}/media/{mid}"), "created_at": stamp}))
        for _ in range(3):
            upload(c, h)
        assert all(store.get(f"houses/{h}/media/{d}") is None for d in drafts)
        assert all(store.get(f"houses/{h}/media/{k}") for k in kept)


def test_leaving_reads_only_the_houses_own_invites():
    with TestClient(create_app(LOCAL)) as c:
        mine = house(c)
        other = c.post("/api/houses", headers=auth("mallory"), json={"name": "m", "display_name": "M"}).json()["id"]
        for _ in range(30):
            c.post(f"/api/houses/{other}/invites", headers=auth("mallory"))
        store, real_scan, seen = c.app.state.store, c.app.state.store.scan, []
        store.scan = lambda collection: seen.append(collection) or real_scan(collection)
        assert c.delete(f"/api/houses/{mine}", headers=auth()).status_code == 204
        store.scan = real_scan
        assert "invites" not in seen
        assert len([1 for _, i in store.scan("invites") if i["house_id"] == other]) == 30



def test_one_visible_character_cannot_carry_a_huge_text():
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        huge = "a" + "\u0301" * 30000
        assert c.post(f"/api/houses/{h}/completions", headers=auth(), json={**sound(), "caption": huge}).status_code == 422
        family = "👩🏻\u200d❤️\u200d💋\u200d👨🏼" * 3
        assert c.post(f"/api/houses/{h}/completions", headers=auth(), json={**sound(), "caption": family}).status_code in (200, 201)



def test_an_invite_stops_working_when_its_creator_has_left():
    with TestClient(create_app(LOCAL)) as c:
        h = house(c)
        code = c.post(f"/api/houses/{h}/invites", headers=auth()).json()["token"]
        c.post("/api/join", headers=auth("bob"), json={"token": code, "display_name": "bob"})
        late = c.post(f"/api/houses/{h}/invites", headers=auth("bob")).json()["token"]
        # make bob's late invite survive the cleanup, as if minted while he was moving out
        invites = [(p, i) for p, i in c.app.state.store.scan("invites") if i.get("created_by") == "bob"]
        assert c.post(f"/api/houses/{h}/leave", headers=auth("bob")).status_code == 204
        for path, invite in invites:
            c.app.state.store.set(path, invite)
        assert c.post("/api/invites/preview", headers=auth("mallory"), json={"token": late}).status_code == 404
        assert c.post("/api/join", headers=auth("mallory"), json={"token": late, "display_name": "m"}).status_code == 404
