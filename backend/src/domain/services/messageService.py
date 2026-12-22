from infrastructure.database.repositories.messageRepository import MessageRepository
from infrastructure.database.repositories.chatRepository import ChatRepository
from infrastructure.database.repositories.friendshipRepository import FriendshipRepository
from infrastructure.database.models.messageModel import MessageModel
from domain.services.chatService import ChatService
from domain.entities.message import Message
from schemas.paginationSchemas import PaginationParams, PaginatedResponse
from security.sanitizer import Sanitizer
from exceptions.baseExceptions import NoHarmException
from infrastructure.external import fcmService
from websocket import emitter
from core import metrics
from core.config import config
from core.requestContext import inHttpRequest
from core.roles import isOfficial
from infrastructure.database.repositories.userRepository import UserRepository
from core.database import Database
from typing import Optional, overload

import time
from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import UUID



# Shared by the REST schema and the socket path, which has no schema at all.
MAX_MESSAGE_LENGTH = 2000


@contextmanager
def _countRefusal():
    try:
        yield
    except NoHarmException as e:
        if e.statusCode < 500:
            # A repository's 404 carries no errorCode of its own.
            code = "NOT_FOUND" if e.statusCode == 404 else e.errorCode
            metrics.messagesRejected.labels(metrics.known(code, metrics.MESSAGE_REFUSALS)).inc()
        raise


class MessageService:
    def __init__(self, db):
        self.database: Database = db
        self.messageRepository = MessageRepository(self.database)
        self.chatRepository = ChatRepository(self.database)
        self.friendshipRepository = FriendshipRepository(self.database)

    # ── reads ─────────────────────────────────────────────────────────────────

    def _assertParticipant(self, chatId: UUID, requestingUserId: str) -> None:
        """Refuse anyone who is not one of the chat's two participants (§5.3, §9.2).

        The read endpoints used to take `currentUserId` and ignore it, leaving
        the `tb_4` RLS policy as the *only* thing standing between a chat id and
        someone else's conversation. That is the wrong shape for this codebase:
        RLS is documented as defence in depth, not the access-control layer, and
        here it was the entire layer. A role that bypasses RLS — a superuser, a
        future migration that drops the policy, a query run outside a request —
        turned `GET /messages/chat/{id}` into a way to read any conversation
        from a public id. `markAsRead` and `markAllAsRead` already checked this;
        the reads simply never did.
        """
        chat = self.chatRepository.findById(chatId)
        if str(chat.sender) != str(requestingUserId) and str(chat.reciver) != str(requestingUserId):
            raise NoHarmException(
                statusCode=403,
                errorCode="FORBIDDEN",
                message="You are not a participant in this chat."
            )

    @overload
    def getByChatId(self, chatId: UUID, requestingUserId: str, params: None = None) -> list[Message]: ...
    @overload
    def getByChatId(self, chatId: UUID, requestingUserId: str, params: PaginationParams) -> PaginatedResponse[Message]: ...
    def getByChatId(self, chatId: UUID, requestingUserId: str, params: Optional[PaginationParams] = None) -> list[Message] | PaginatedResponse[Message]:
        self._assertParticipant(chatId, requestingUserId)
        return self.messageRepository.findByChatId(chatId, params)

    def get(self, messageId: UUID) -> Message:
        return self.messageRepository.findById(messageId)

    @overload
    def getUnreadByChatId(self, chatId: UUID, requestingUserId: str, params: None = None) -> list[Message]: ...
    @overload
    def getUnreadByChatId(self, chatId: UUID, requestingUserId: str, params: PaginationParams) -> PaginatedResponse[Message]: ...
    def getUnreadByChatId(self, chatId: UUID, requestingUserId: str, params: Optional[PaginationParams] = None) -> list[Message] | PaginatedResponse[Message]:
        self._assertParticipant(chatId, requestingUserId)
        return self.messageRepository.findUnreadByChatId(chatId, params)

    # ── send (§5.1) ───────────────────────────────────────────────────────────

    def sendMessage(self, chatId: UUID, senderId: str, content: str) -> Message:
        """Send a message to a chat.

        Rules (§5.1):
        - Chat must be enabled (or pending, which auto-activates on first message)
        - No block between the two, in either direction
        - Sender must be the authenticated user (ownership)
        - Content is sanitised; empty after sanitisation → 400
        - Content longer than MAX_MESSAGE_LENGTH → 400. The REST schema caps it
          too, but the socket path arrives here with nothing in between, so this
          is the check both paths share
        - status = unread, sendAt = now
        """
        started = time.perf_counter()
        with _countRefusal():
            created = self._send(chatId, senderId, content)
        transport = "rest" if inHttpRequest() else "socket"
        metrics.messagesSent.labels(transport).inc()
        metrics.messageLength.observe(len(content))
        metrics.messageDuration.labels(transport).observe(time.perf_counter() - started)
        return created

    def _send(self, chatId: UUID, senderId: str, content: str) -> Message:
        if not isinstance(content, str):
            raise NoHarmException(
                statusCode=400,
                errorCode="INVALID_DATA",
                message="Message content must be text."
            )
        if len(content) > MAX_MESSAGE_LENGTH:
            raise NoHarmException(
                statusCode=400,
                errorCode="MESSAGE_TOO_LONG",
                message=f"Messages can be at most {MAX_MESSAGE_LENGTH} characters."
            )

        chat = self.chatRepository.findById(chatId)

        # Ownership check — sender must be a participant (§9.2)
        if str(chat.sender) != str(senderId) and str(chat.reciver) != str(senderId):
            raise NoHarmException(
                statusCode=403,
                errorCode="FORBIDDEN",
                message="You are not a participant in this chat."
            )

        # A conversation with an official account is one-way. The app hides
        # the composer, and this is what makes that more than cosmetic.
        if ChatService.isOfficialChat(chat) and not isOfficial(senderId):
            raise ChatService._officialReadOnly()

        # A block closes a conversation that predates it, both ways. Same
        # answer as a closed chat, so the API never says who blocked whom.
        if self.friendshipRepository.isBlockedBetween(str(chat.sender), str(chat.reciver)):
            raise NoHarmException(
                statusCode=400,
                errorCode="CHAT_CLOSED",
                message="Messages can only be sent to an active chat."
            )

        # §4.1 / §5.1 — auto-activate pending chat on first message
        if chat.status == config.STATUS_CODES.get("pending"):
            self.chatRepository.updateStatus(chatId, config.STATUS_CODES["enabled"])
        elif chat.status != config.STATUS_CODES.get("enabled"):
            raise NoHarmException(
                statusCode=400,
                errorCode="CHAT_CLOSED",
                message="Messages can only be sent to an active chat."
            )

        # §9.3 — sanitise content
        sanitised = Sanitizer.cleanHtml(content)
        if not sanitised or not sanitised.strip():
            raise NoHarmException(
                statusCode=400,
                errorCode="EMPTY_MESSAGE",
                message="Message content cannot be empty."
            )

        newMessage = MessageModel(
            chat=chatId,
            sender=senderId,
            message=sanitised.strip(),
            status=config.STATUS_CODES["unread"],
            send_at=datetime.now(timezone.utc),
            recived_at=None
        )
        created = self.messageRepository.create(newMessage)

        # §5.1 — realtime fan-out + push. Done here (not in the route or the
        # socket handler) so both send paths behave identically.
        peerId = str(chat.reciver) if str(chat.sender) == str(senderId) else str(chat.sender)
        emitter.notifyNewMessage(created, [str(chat.sender), str(chat.reciver)])
        fcmService.sendPushToUser(peerId, "New message", sanitised.strip()[:200], category="messages")

        return created

    def sendMessageToUser(self, senderId: str, recipientId: str, content: str) -> Message:
        """Send a message to another user, creating the chat if none exists yet (§4.1 / §5.1).

        Resolves (or creates) the chat between the two users via ChatService.getOrCreate
        — which enforces that they are accepted friends — then delegates to sendMessage,
        which auto-activates the freshly created pending chat and persists the message.
        """
        with _countRefusal():
            chat = ChatService(self.database).getOrCreate(senderId, recipientId)
        return self.sendMessage(chat.id, senderId, content)

    # ── broadcast (official accounts only) ───────────────────────────────────

    def broadcast(self, officialId: str, content: str) -> int:
        """Send one message from an official account to every active user.

        Each recipient gets it in their own conversation with the account —
        created on the spot, no friendship needed — so it lands where every
        other message does, with the same realtime event and push. Nobody can
        reply: see the read-only check in `sendMessage`.

        Deleted, banned and blocked accounts are skipped (`findAll`'s default),
        as are the official accounts themselves. One recipient failing does not
        stop the rest. Returns how many it reached.

        Synchronous: fine for the user base this runs against today; past a
        few thousand accounts it belongs on a queue.
        """
        if not isOfficial(officialId):
            raise NoHarmException(statusCode=404, errorCode="NOT_FOUND", message="Not found.")

        sanitised = (Sanitizer.cleanHtml(content) or "").strip()
        if not sanitised:
            raise NoHarmException(
                statusCode=400,
                errorCode="EMPTY_MESSAGE",
                message="Message content cannot be empty."
            )

        chatService = ChatService(self.database)
        recipients = [
            u.id for u in UserRepository(self.database).findAll()
            if not isOfficial(u.id)
        ]

        sent = 0
        for recipientId in recipients:
            try:
                chat = chatService.getOrCreateOfficial(officialId, recipientId)
                created = self.messageRepository.create(MessageModel(
                    chat=chat.id,
                    sender=officialId,
                    message=sanitised,
                    status=config.STATUS_CODES["unread"],
                    send_at=datetime.now(timezone.utc),
                    recived_at=None
                ))
                metrics.messagesSent.labels("rest").inc()
                emitter.notifyNewMessage(created, [officialId, str(recipientId)])
                fcmService.sendPushToUser(str(recipientId), "NoHarm", sanitised[:200], category="messages")
                sent += 1
            except NoHarmException:
                continue
        return sent

    # ── read receipts (§5.3) ──────────────────────────────────────────────────

    def markAsRead(self, messageId: UUID, requestingUserId: str) -> Message:
        """Mark a single message as read. Idempotent — already-read messages are skipped.

        Only chat participants may mark messages as read (§5.3, §9.2).
        """
        msg = self.messageRepository.findById(messageId)
        if msg.status == config.STATUS_CODES.get("read"):
            return msg
        # You cannot read your own message. Marking it read here put a read
        # receipt on the sender's own bubble without the peer ever opening the
        # chat — the same hole `markAllAsRead` had in bulk.
        if str(msg.sender) == str(requestingUserId):
            return msg
        chat = self.chatRepository.findById(msg.chat)
        if str(chat.sender) != str(requestingUserId) and str(chat.reciver) != str(requestingUserId):
            raise NoHarmException(
                statusCode=403,
                errorCode="FORBIDDEN",
                message="You are not a participant in this chat."
            )
        updated = self.messageRepository.markAsRead(messageId)
        emitter.emitToChat(
            chat.id,
            "message_read",
            {"chatId": str(chat.id), "messageId": str(messageId), "readerId": str(requestingUserId)},
            [str(chat.sender), str(chat.reciver)],
        )
        return updated

    def markAllAsRead(self, chatId: UUID, requestingUserId: str) -> bool:
        """Mark the messages `requestingUserId` received in this chat as read.

        Only chat participants may perform this action (§5.3, §9.2), and only
        the peer's messages are touched: a user never reads their own.
        """
        chat = self.chatRepository.findById(chatId)
        if str(chat.sender) != str(requestingUserId) and str(chat.reciver) != str(requestingUserId):
            raise NoHarmException(
                statusCode=403,
                errorCode="FORBIDDEN",
                message="You are not a participant in this chat."
            )
        result = self.messageRepository.markAllAsRead(chatId, str(requestingUserId))
        emitter.notifyMessagesRead(
            chatId,
            [str(chat.sender), str(chat.reciver)],
            str(requestingUserId),
        )
        return result

    # ── passthrough ───────────────────────────────────────────────────────────

    def create(self, newMessage: Message) -> Message:
        return self.messageRepository.create(newMessage)

    def updateStatus(self, messageId: UUID, status: int) -> Message:
        return self.messageRepository.updateStatus(messageId, status)
