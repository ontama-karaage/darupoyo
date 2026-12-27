from types import SimpleNamespace

from src.app.notify import Notifier


def test_message_is_data_for_web_and_alert_for_ios():
    message = Notifier.build_message(["t" * 30], "ぽよが洗濯したよ", "ほめにいこ", "/")
    assert message.data == {"title": "ぽよが洗濯したよ", "body": "ほめにいこ", "link": "/"}
    assert message.webpush.headers["Urgency"] == "high"
    alert = message.apns.payload.aps.alert
    assert (alert.title, alert.body) == ("ぽよが洗濯したよ", "ほめにいこ")
    assert message.apns.payload.aps.sound == "default"
    # data only for web: no top-level notification, or the browser would show it twice
    assert message.notification is None


class ThirdPartyAuthError(Exception):
    pass


class UnregisteredError(Exception):
    pass


def test_failure_counts_name_each_kind_of_failed_device():
    ok = SimpleNamespace(success=True, exception=None)
    apns = SimpleNamespace(success=False, exception=ThirdPartyAuthError("Invalid APNs credential."))
    gone = SimpleNamespace(success=False, exception=UnregisteredError())
    unknown = SimpleNamespace(success=False, exception=None)
    assert Notifier.failure_counts([ok, ok]) == {}
    assert Notifier.failure_counts([ok, apns, apns, gone, unknown]) == {"ThirdPartyAuthError": 2, "UnregisteredError": 1, "Unknown": 1}
