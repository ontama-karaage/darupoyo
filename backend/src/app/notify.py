"""Phone notifications through Firebase Cloud Messaging (web push).

- A friend clears a chore: the other members hear about it in the gal voice they picked.
- A friend shares 「うちらのなう」: the same, inviting them to go and look (#157).
- 19:00 (Cloud Scheduler): members with nothing done today get a gentle, no-blame nudge.

Tokens live in notify/{uid}, which the browser cannot read (Firestore rules deny it).
Without Firebase (local/dev) messages are only recorded in `sent`, so tests can check them.
"""

from urllib.parse import urlencode
import hashlib
import logging
import random

from . import budget, gals
from .accounts import require_active

MAX_TOKENS = 5
GAL_CHOICES = (*gals.GALS, "random")

FRIEND_FALLBACK = {
    "heisei": ["{name}が{reward}ゲットしたらしいよ〜！ほめにいこ↑↑", "{name}、{chore}やったってチョー神じゃん！ほめよ〜"],
    "reiwa": ["{name}が{reward}手に入れたらしいよー。褒めよー。", "{name}、{chore}してて えぐ。ほめに行こ"],
    "kuro": ["{name}が{chore}やったって！ウチらでほめてやろ", "{name}が{reward}ゲット。やるじゃん、ほめにいこ"],
    "hime": ["{name}ちゃんが{reward}ゲットしたんだって♡ ほめてあげよ♡", "{name}ちゃん、{chore}えらいこ♡ いっしょにほめよ♡"],
}
EVENING_FALLBACK = {
    "heisei": ["今日はまだだけど、休みにしちゃう？？？ あたしはどっちでもアゲだし↑↑"],
    "reiwa": ["今日はまだやってないけど、休みにしちゃう？？？ それもありよりのあり"],
    "kuro": ["今日はまだだけど、休みにしちゃう？？？ 休むのも自分の機嫌とりっしょ"],
    "hime": ["今日はまだだけど、お休みにしちゃう？？？ 姫はどっちでも味方だよ♡"],
}
FRIEND_RULE = (
    "家の友だちが家事をしたことを、スマホの通知でユーザーに知らせる一言を書く。"
    "その友だちをいっしょにほめに行こうと誘う。40文字以内の1文。かぎかっこは付けない。"
)
# Notification titles say what happened; the phone already shows the app name, so
# a title of 「だるぽよ」 read as 「だるぽよ from だるぽよ」 (#143).
DONE = {"laundry": "洗濯した", "meal": "ごはんを食べた", "dryer": "髪を乾かした", "garbage": "ゴミを出した"}
MOMENT_RULE = (
    "家の友だちが「なう」の写真を共有したことを、スマホの通知でユーザーに知らせる一言を書く。"
    "何が写っているかはわからないので「自撮り」など中身を決めつけない。"
    "見に行こうと誘う。写真は見えていないので見た目には触れない。40文字以内の1文。かぎかっこは付けない。"
)
MOMENT_FALLBACK = {
    "heisei": ["{name}がなうを載せてるよ〜！見にいこ↑↑"],
    "reiwa": ["{name}のなう、上がってる。見に行こ"],
    "kuro": ["{name}がなうをシェアしたって！見てやろ"],
    "hime": ["{name}ちゃんのなう、見にいこ♡"],
}
EVENING_RULE = (
    "19時になっても、ユーザーは今日まだ家事をしていない。スマホの通知で声をかける一言を書く。"
    "責めない・急かさない。「今日は休みにしちゃう？」のように、休んでもいいと伝える。40文字以内の1文。かぎかっこは付けない。"
)


def voice(gal, rng=random):
    """The recipient's gal; 'random' (ノリで) picks one each time."""
    return gal if gal in gals.GALS else rng.choice(list(gals.GALS))


class Notifier:
    def __init__(self, settings, firebase_app=None, praise=None):
        self.settings = settings
        self.app = firebase_app
        self.praise = praise
        self.sent = []  # local/dev: what would have been sent

    # ---------- wording ----------
    def _gemini(self, gal, rule, contents, chore=None, allowed=True):
        client = getattr(self.praise, "client", None)
        if client is None or not allowed:
            return None
        try:
            from google.genai import types

            sheet = gals.GALS[gal]
            # #145: meals follow the same wording rule as the praise (no cooking/eating-out guesses, no 「だるいのに」).
            meal = "\n" + gals.MEAL_RULE if chore == "meal" else ""
            system = f"{rule}{meal}\nあなたは「{sheet['name']}」。{sheet['sheet']}"
            result = client.models.generate_content(
                model=self.settings.model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system, temperature=1.0, max_output_tokens=120
                ),
            )
            text = (result.text or "").strip().strip("「」\"")
            if chore and not gals.acceptable(chore, text):
                return None
            return text if 0 < len(text) <= 60 else None
        except Exception:  # noqa: BLE001 -- notifications are best effort
            logging.getLogger(__name__).warning("notify_text_unavailable")
            return None

    def friend_text(self, gal, name, chore, allowed=True):
        gal = voice(gal)
        facts = dict(name=name, chore=gals.CHORES[chore], reward=gals.REWARDS[chore])
        made = self._gemini(gal, FRIEND_RULE, "友だち：{name}／家事：{chore}／ごほうび：{reward}".format(**facts), chore=chore, allowed=allowed)
        return made or random.choice(FRIEND_FALLBACK[gal]).format(**facts)

    def moment_text(self, gal, name, allowed=True):
        gal = voice(gal)
        made = self._gemini(gal, MOMENT_RULE, f"友だち：{name}", allowed=allowed)
        return made if made and gals.moment_acceptable(made) else random.choice(MOMENT_FALLBACK[gal]).format(name=name)

    def evening_text(self, gal):
        gal = voice(gal)
        return self._gemini(gal, EVENING_RULE, "今日の家事：まだ0個") or random.choice(EVENING_FALLBACK[gal])

    # ---------- delivery ----------
    def send(self, store, uid, body, link="/", title="だるぽよ"):
        """Send to every device of uid; drop tokens the push service says are gone."""
        record = store.get(f"notify/{uid}") or {}
        tokens = record.get("tokens", [])
        if not tokens:
            return 0
        if self.app is None:
            self.sent.append({"uid": uid, "title": title, "body": body, "tokens": list(tokens), "link": link})
            return len(tokens)
        from firebase_admin import messaging

        message = self.build_message(tokens, title, body, link)
        try:
            result = messaging.send_each_for_multicast(message, app=self.app)
        except Exception:  # noqa: BLE001 -- never fail the request that triggered it
            logging.getLogger(__name__).warning("notify_send_failed")
            return 0
        failures = self.failure_counts(result.responses)
        if failures:
            # Per-device failures do not raise. Without this, a broken APNs key (ThirdPartyAuthError)
            # looked like success while no iPhone got anything. Error kinds and counts only, no uid or token.
            logging.getLogger(__name__).warning(
                "notify_delivery_failed " + " ".join(f"{kind}={count}" for kind, count in sorted(failures.items()))
            )
        gone = [
            token
            for token, response in zip(tokens, result.responses, strict=False)
            if not response.success
            and type(response.exception).__name__ in ("UnregisteredError", "SenderIdMismatchError")
        ]
        if gone:
            store.atomic(lambda tx: self._drop(tx, uid, gone))
        return result.success_count

    @staticmethod
    def failure_counts(responses):
        """How many devices failed, by error kind (e.g. {"ThirdPartyAuthError": 2})."""
        counts = {}
        for response in responses:
            if not response.success:
                kind = type(response.exception).__name__ if response.exception else "Unknown"
                counts[kind] = counts.get(kind, 0) + 1
        return counts

    @staticmethod
    def build_message(tokens, title, body, link="/"):
        """Web tokens get data only (the page's service worker shows it, so it never appears twice).
        iOS app tokens have no service worker, so APNs gets a visible alert; web tokens ignore `apns`."""
        from firebase_admin import messaging

        return messaging.MulticastMessage(
            tokens=tokens,
            data={"title": title, "body": body, "link": link},
            webpush=messaging.WebpushConfig(headers={"Urgency": "high", "TTL": "21600"}),
            apns=messaging.APNSConfig(
                headers={"apns-priority": "10"},
                payload=messaging.APNSPayload(aps=messaging.Aps(alert=messaging.ApsAlert(title=title, body=body), sound="default")),
            ),
        )

    @staticmethod
    def _drop(tx, uid, gone):
        record = tx.get(f"notify/{uid}")
        if not record:
            return
        record["tokens"] = [t for t in record.get("tokens", []) if t not in gone]
        tx.set(f"notify/{uid}", record)

    # ---------- events ----------
    def friend_cleared(self, store, house, uid, chore, post_id=None):
        name = house["members"].get(uid, {}).get("display_name", "住人")
        ai = None  # decided once per event, only if someone will be notified
        for member in house["member_ids"]:
            record = store.get(f"notify/{member}") or {} if member != uid else {}
            if record.get("tokens"):
                ai = budget.take(store, uid) if ai is None else ai
                self.send(store, member, self.friend_text(record.get("gal"), name, chore, ai), link="/#" + urlencode({"house": house["id"], "post": post_id, "kind": "post"}) if post_id else "/", title=f"{name}が{DONE[chore]}よ")

    def friend_moment(self, store, house, uid, post_id=None):
        """#157: the other members hear that someone shared 「うちらのなう」."""
        name = house["members"].get(uid, {}).get("display_name", "住人")
        ai = None  # decided once per event, only if someone will be notified
        for member in house["member_ids"]:
            record = store.get(f"notify/{member}") or {} if member != uid else {}
            if record.get("tokens"):
                ai = budget.take(store, uid) if ai is None else ai
                self.send(store, member, self.moment_text(record.get("gal"), name, ai), link="/#" + urlencode({"house": house["id"], "post": post_id, "kind": "moment"}) if post_id else "/", title=f"{name}がなうをシェアしたよ")

    def evening(self, store, day):
        """Nudge everyone who has done nothing today in any of their houses (once per person)."""
        done, members = set(), set()
        before = None
        while True:  # every house, page by page (a fixed page let extra houses crowd others out)
            page = store.list("houses", limit=500, before=before)
            for house in page:
                state = store.get(f"houses/{house['id']}/days/{day}") or {}
                done.update(uid for uid, chores in state.get("completed", {}).items() if chores)
                members.update(house.get("member_ids", []))
            if len(page) < 500:
                break
            before = page[-1]["id"]
        nudged = 0
        for uid in sorted(members - done):
            record = store.get(f"notify/{uid}") or {}
            if record.get("tokens") and record.get("last_evening") != day:
                gal = voice(record.get("gal"))
                if self.send(store, uid, self.evening_text(gal), title=f"{gals.GALS[gal]['name']}から"):
                    nudged += 1
                store.atomic(lambda tx, uid=uid: self._mark_evening(tx, uid, day))
        return nudged

    @staticmethod
    def _mark_evening(tx, uid, day):
        record = tx.get(f"notify/{uid}")
        if not record:
            return
        record["last_evening"] = day
        tx.set(f"notify/{uid}", record)

    # ---------- settings ----------
    @staticmethod
    def save(store, uid, token=None, enabled=True, gal=None):
        """One device token belongs to one account: registering it here takes it away
        from whoever registered it before (the previous account on a shared device)."""
        index = f"notify_tokens/{hashlib.sha256(token.encode()).hexdigest()}" if token else None

        def run(tx):
            require_active(tx, uid)
            record = tx.get(f"notify/{uid}") or {"uid": uid, "tokens": []}
            owner = tx.get(index) if index else None
            previous = owner["uid"] if owner and owner.get("uid") != uid else None
            # Only registering takes a token over; turning it off touches nobody else.
            other = tx.get(f"notify/{previous}") if previous and token and enabled else None
            tokens = [t for t in record.get("tokens", []) if t != token]
            if token and enabled:
                tokens = [token, *tokens][:MAX_TOKENS]
            record["tokens"] = tokens
            if gal in GAL_CHOICES:
                record["gal"] = gal
            tx.set(f"notify/{uid}", record)
            if other and token in other.get("tokens", []):
                other["tokens"] = [t for t in other["tokens"] if t != token]
                tx.set(f"notify/{previous}", other)
            if index and token and enabled:
                tx.set(index, {"uid": uid})
            elif index and owner and not previous:
                tx.delete(index)
            return {"enabled": bool(token and enabled), "devices": len(tokens), "gal": record.get("gal")}

        return store.atomic(run)
