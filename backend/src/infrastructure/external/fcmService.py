import logging

from core import metrics
from infrastructure.external.externalCall import errorCode, externalCall
from infrastructure.external.firebaseApp import getFirebaseApp

logger = logging.getLogger(__name__)


# The push categories a user can switch off, each the name of a column on
# `NotificationModel` (migration 20260928_01). A push sent without a category
# goes to every enabled device — badges today, which only the master switch
# (unregistering the token) silences.
CATEGORIES = ("messages", "friends", "community")


def sendPushToUser(user_id: str, title: str, body: str, category: str | None = None) -> None:
    from core.database import database
    from infrastructure.database.models.notificationModel import NotificationModel
    from core.config import config as appConfig

    if category is not None and category not in CATEGORIES:
        # A typo here would silently push to everyone, or to no one.
        raise ValueError(f"unknown push category: {category}")

    db = database.session
    try:
        query = db.query(NotificationModel).filter(
            NotificationModel.user_id == user_id,
            NotificationModel.status == appConfig.STATUS_CODES["enabled"],
        )
        if category is not None:
            query = query.filter(getattr(NotificationModel, category).is_(True))
        devices = query.all()
        tokens = [d.device_fcm for d in devices]
        sendPush(tokens, title, body, category or "badges")
    except Exception:
        # Neither the user id nor the message: the message of a query error
        # carries its parameters.
        logger.exception("sendPushToUser failed")
    finally:
        db.close()


def sendPush(tokens: list[str], title: str, body: str, category: str = "badges") -> None:
    if not tokens:
        metrics.pushSends.labels(category, "no_device").inc()
        return

    app = getFirebaseApp()
    if app is None:
        logger.debug("FCM not configured — skipping push")
        metrics.pushSends.labels(category, "failed").inc(len(tokens))
        return

    try:
        from firebase_admin import messaging

        message = messaging.MulticastMessage(
            notification=messaging.Notification(title=title, body=body),
            tokens=tokens,
        )
        with externalCall("fcm"):
            response = messaging.send_each_for_multicast(message)
    except Exception:
        metrics.pushSends.labels(category, "failed").inc(len(tokens))  # externalCall logged it
        return

    metrics.pushSends.labels(category, "sent").inc(response.success_count)
    if response.failure_count:
        metrics.pushSends.labels(category, "failed").inc(response.failure_count)
        for result in response.responses:
            if isinstance(result.exception, (messaging.UnregisteredError, messaging.SenderIdMismatchError)):
                metrics.pushInvalidTokens.inc()
            elif result.exception is not None:
                metrics.externalFailures.labels("fcm", errorCode(result.exception)).inc()
        logger.warning(f"FCM: {response.failure_count}/{len(tokens)} tokens failed")
