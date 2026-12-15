"""
Integration tests: AP Checker endpoints — invoices list, review queue,
approve/retry/dismiss, vendor map.
"""
import json
import pytest


pytestmark = pytest.mark.integration


class TestAPInvoicesEndpoint:
    def test_invoices_returns_200(self, client):
        r = client.get("/api/ap/invoices")
        assert r.status_code == 200

    def test_invoices_returns_list(self, client):
        r = client.get("/api/ap/invoices")
        data = r.get_json()
        assert isinstance(data, list)

    def test_invoices_filter_by_status_fetched(self, client):
        r = client.get("/api/ap/invoices?status=fetched")
        assert r.status_code == 200

    def test_invoices_filter_by_status_review(self, client):
        r = client.get("/api/ap/invoices?status=review")
        assert r.status_code == 200

    def test_invoices_filter_by_vendor(self, client):
        r = client.get("/api/ap/invoices?vendor=TestVendor")
        assert r.status_code == 200

    def test_invoices_row_has_id(self, client):
        r = client.get("/api/ap/invoices")
        rows = r.get_json()
        if rows:
            assert "id" in rows[0]


class TestAPReviewQueueEndpoint:
    def test_review_queue_returns_200(self, client):
        r = client.get("/api/ap/review-queue")
        assert r.status_code == 200

    def test_review_queue_returns_list(self, client):
        r = client.get("/api/ap/review-queue")
        data = r.get_json()
        assert isinstance(data, list)


class TestAPApproveEndpoint:
    def test_approve_missing_id_returns_error(self, client):
        r = client.post("/api/ap/approve",
                        data=json.dumps({}),
                        content_type="application/json")
        assert r.status_code in (400, 422)

    def test_approve_nonexistent_invoice(self, client):
        r = client.post("/api/ap/approve",
                        data=json.dumps({"invoice_id": 99999}),
                        content_type="application/json")
        # UPDATE with no matching rows returns 200 (idempotent); script may 404/500
        assert r.status_code in (200, 400, 404, 500)

    def test_approve_returns_json(self, client):
        r = client.post("/api/ap/approve",
                        data=json.dumps({"invoice_id": 99999}),
                        content_type="application/json")
        assert r.is_json


class TestAPRetryEndpoint:
    def test_retry_missing_id_returns_error(self, client):
        r = client.post("/api/ap/retry",
                        data=json.dumps({}),
                        content_type="application/json")
        assert r.status_code in (400, 422)

    def test_retry_nonexistent_invoice(self, client):
        r = client.post("/api/ap/retry",
                        data=json.dumps({"invoice_id": 99999}),
                        content_type="application/json")
        assert r.status_code in (400, 404, 500)


class TestAPDismissEndpoint:
    def test_dismiss_missing_id_returns_error(self, client):
        r = client.post("/api/ap/dismiss",
                        data=json.dumps({}),
                        content_type="application/json")
        assert r.status_code in (400, 422)

    def test_dismiss_nonexistent_invoice(self, client):
        r = client.post("/api/ap/dismiss",
                        data=json.dumps({"invoice_id": 99999}),
                        content_type="application/json")
        assert r.status_code in (200, 400, 404)


class TestAPReclassifyEndpoint:
    def test_reclassify_missing_body_returns_error(self, client):
        r = client.post("/api/ap/review-reclassify",
                        data=json.dumps({}),
                        content_type="application/json")
        assert r.status_code in (400, 422)

    def test_promote_refuses_duplicate_active_attachment(self, client):
        """Finding 4 behavioural proof: promoting a review row must return 409
        when an ACTIVE row with the same attachment_filename already exists,
        and must NOT trip on the review row itself."""
        from db.connection import get_connection
        conn = get_connection("ap")
        try:
            conn.execute(
                "DELETE FROM invoices WHERE gmail_message_id IN "
                "('__f4_review__', '__f4_active__')"
            )
            cur = conn.execute(
                "INSERT INTO invoices (gmail_message_id, attachment_filename, "
                "status, inbox_path) VALUES "
                "('__f4_review__', '__f4_dup.pdf', 'review', 'Inbox/_Review/__f4_dup.pdf') RETURNING id"
            )
            review_id = cur.fetchone()["id"]
            conn.execute(
                "INSERT INTO invoices (gmail_message_id, attachment_filename, "
                "status, inbox_path) VALUES "
                "('__f4_active__', '__f4_dup.pdf', 'fetched', 'Inbox/Vendor/__f4_dup.pdf')"
            )
            conn.commit()
        finally:
            conn.close()

        try:
            r = client.post("/api/ap/review-reclassify",
                            data=json.dumps({"invoice_id": review_id,
                                             "action": "promote"}),
                            content_type="application/json")
            assert r.status_code == 409, f"expected 409, got {r.status_code}: {r.get_json()}"
        finally:
            conn = get_connection("ap")
            conn.execute(
                "DELETE FROM invoices WHERE gmail_message_id IN "
                "('__f4_review__', '__f4_active__')"
            )
            conn.commit()
            conn.close()


class TestAPVendorMapEndpoint:
    def test_vendor_map_get_returns_200(self, client):
        r = client.get("/api/ap/vendor-map")
        assert r.status_code == 200

    def test_vendor_map_get_returns_json(self, client):
        r = client.get("/api/ap/vendor-map")
        assert r.is_json

    def test_vendor_map_post_empty_body(self, client):
        r = client.post("/api/ap/vendor-map",
                        data=json.dumps({}),
                        content_type="application/json")
        assert r.status_code in (200, 400)


class TestAPInboxTriageEndpoint:
    def test_inbox_triage_returns_200(self, client):
        r = client.get("/api/ap/inbox-triage")
        assert r.status_code == 200

    def test_inbox_triage_returns_json(self, client):
        r = client.get("/api/ap/inbox-triage")
        assert r.is_json


class TestAPInvoiceDeleteEndpoint:
    def test_invoice_delete_nonexistent(self, client):
        r = client.delete("/api/ap/invoice/99999")
        assert r.status_code in (200, 404)
