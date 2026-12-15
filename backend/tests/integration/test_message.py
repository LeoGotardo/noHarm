import pytest
from helpers import open_chat, register


class TestSendMessage:
    def test_send_message_returns_201_unread(self, client, user_a, user_b):
        chat_id = open_chat(client, user_a, user_b)
        resp = client.post(
            "/messages",
            json={"chatId": chat_id, "content": "hello integration"},
            headers=user_a["headers"],
        )
        assert resp.status_code == 201
        body = resp.json()
        assert body["status"] == 7  # unread
        # Asymmetric on purpose or not, this is the contract: SendMessageRequest
        # takes `content`, MessageResponse returns `message`.
        assert body["message"] == "hello integration"

    def test_get_messages_by_chat(self, client, user_a, user_b):
        chat_id = open_chat(client, user_a, user_b)
        client.post("/messages", json={"chatId": chat_id, "content": "msg1"}, headers=user_a["headers"])
        client.post("/messages", json={"chatId": chat_id, "content": "msg2"}, headers=user_a["headers"])

        resp = client.get(f"/messages/chat/{chat_id}", headers=user_a["headers"])
        assert resp.status_code == 200
        assert resp.json()["total"] == 2

    def test_get_unread_messages(self, client, user_a, user_b):
        chat_id = open_chat(client, user_a, user_b)
        client.post("/messages", json={"chatId": chat_id, "content": "unread msg"}, headers=user_a["headers"])

        resp = client.get(f"/messages/chat/{chat_id}/unread", headers=user_b["headers"])
        assert resp.status_code == 200
        assert resp.json()["total"] >= 1


class TestMarkRead:
    def test_mark_single_message_as_read(self, client, user_a, user_b):
        chat_id = open_chat(client, user_a, user_b)
        msg = client.post(
            "/messages",
            json={"chatId": chat_id, "content": "read me"},
            headers=user_a["headers"],
        ).json()

        resp = client.put(f"/messages/{msg['id']}/read", headers=user_b["headers"])
        assert resp.status_code == 200
        assert resp.json()["status"] == 8  # read

    def test_mark_all_messages_as_read(self, client, user_a, user_b):
        chat_id = open_chat(client, user_a, user_b)
        for i in range(3):
            client.post("/messages", json={"chatId": chat_id, "content": f"msg{i}"}, headers=user_a["headers"])

        resp = client.put(f"/messages/chat/{chat_id}/read", headers=user_b["headers"])
        assert resp.status_code == 200

        unread = client.get(f"/messages/chat/{chat_id}/unread", headers=user_b["headers"])
        assert unread.json()["total"] == 0


class TestBlockedChat:
    @pytest.mark.parametrize("blocker", ["a", "b"])
    def test_block_closes_an_existing_chat_both_ways(self, client, user_a, user_b, blocker):
        chat_id = open_chat(client, user_a, user_b)
        me, them = (user_a, user_b) if blocker == "a" else (user_b, user_a)
        resp = client.post(f"/users/{them['uid']}/block", headers=me["headers"])
        assert resp.status_code in (200, 201), resp.text

        for sender in (user_a, user_b):
            resp = client.post("/messages", json={"chatId": chat_id, "content": "hi"}, headers=sender["headers"])
            # The route re-wraps every NoHarmException as HTTPException, so
            # REST carries the message, not the CHAT_CLOSED code.
            assert resp.status_code == 400, resp.text
            assert resp.json()["message"] == "Messages can only be sent to an active chat."


class TestMessageRLS:
    def test_user_c_cannot_read_messages_in_a_b_chat(self, client, user_a, user_b):
        user_c = register(client)
        chat_id = open_chat(client, user_a, user_b)
        client.post("/messages", json={"chatId": chat_id, "content": "secret"}, headers=user_a["headers"])

        resp = client.get(f"/messages/chat/{chat_id}", headers=user_c["headers"])
        if resp.status_code == 200:
            assert resp.json()["total"] == 0
        else:
            assert resp.status_code in (403, 404)
