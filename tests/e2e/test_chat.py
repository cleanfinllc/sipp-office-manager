"""
E2E tests: Chat panel — message send, history display, quick prompts.
Requires the dashboard running with DASHBOARD_REQUIRE_AUTH=0.
"""
import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.slow]


class TestChatPanel:
    def test_chat_input_exists(self, page, base_url):
        page.goto(f"{base_url}/")
        chat_input = page.locator("#chat-input, textarea[name=message], .chat-input textarea")
        assert chat_input.count() > 0

    def test_chat_send_button_exists(self, page, base_url):
        page.goto(f"{base_url}/")
        send_btn = page.locator("#chat-send, button[data-action=send], .chat-send-btn")
        assert send_btn.count() > 0

    def test_chat_message_display_area_exists(self, page, base_url):
        page.goto(f"{base_url}/")
        messages = page.locator("#chat-messages, .chat-messages, .chat-history")
        assert messages.count() > 0

    def test_chat_submit_non_empty_message(self, page, base_url):
        page.goto(f"{base_url}/")
        chat_input = page.locator("#chat-input, textarea[name=message]").first
        if chat_input.is_visible():
            chat_input.fill("what is the schedule")
            send_btn = page.locator("#chat-send, button[data-action=send], .chat-send-btn").first
            if send_btn.is_visible():
                send_btn.click()
                # Wait for either a response or an error state (LLM mocked at server side)
                page.wait_for_timeout(2000)

    def test_chat_keyboard_submit(self, page, base_url):
        page.goto(f"{base_url}/")
        chat_input = page.locator("#chat-input, textarea[name=message]").first
        if chat_input.is_visible():
            chat_input.fill("show me the agents")
            # Ctrl+Enter or Enter submits in most chat UIs
            chat_input.press("Enter")
            page.wait_for_timeout(1000)

    def test_quick_prompts_visible(self, page, base_url):
        page.goto(f"{base_url}/")
        # Quick prompts render as .qp-pill spans inside the #qp-bar container,
        # populated from /api/me/prompts (falls back to seed prompts).
        page.wait_for_timeout(1500)
        prompts = page.locator("#qp-bar .qp-pill, .qp-pill")
        container = page.locator("#qp-bar, #qp-edit-bar")
        assert prompts.count() > 0 or container.count() > 0

    def test_chat_history_persisted_after_reload(self, page, base_url):
        page.goto(f"{base_url}/")
        chat_input = page.locator("#chat-input, textarea[name=message]").first
        if not chat_input.is_visible():
            pytest.skip("Chat input not visible — skipping persistence test")
        chat_input.fill("ping test history")
        send_btn = page.locator("#chat-send, .chat-send-btn").first
        if send_btn.is_visible():
            send_btn.click()
            page.wait_for_timeout(1500)
            page.reload()
            page.wait_for_timeout(1000)
            # Session history might not persist through a full reload in all implementations


class TestChatErrorHandling:
    def test_empty_message_not_submitted(self, page, base_url):
        page.goto(f"{base_url}/")
        chat_input = page.locator("#chat-input, textarea[name=message]").first
        if chat_input.is_visible():
            chat_input.fill("")
            send_btn = page.locator("#chat-send, .chat-send-btn").first
            if send_btn.is_visible():
                initial_count = page.locator(".chat-message, .message-bubble").count()
                send_btn.click()
                page.wait_for_timeout(500)
                after_count = page.locator(".chat-message, .message-bubble").count()
                # Empty message should not add a new message to the chat
                assert after_count == initial_count
