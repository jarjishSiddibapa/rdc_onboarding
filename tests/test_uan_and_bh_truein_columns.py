"""UAN must be exactly 12 characters; the Export Report shows BH approval time, Truein push time and the gap in days."""
import io
from datetime import datetime

import pytest
from openpyxl import load_workbook

from app.extensions import db as _db
from app.models import ApprovalAction, ApprovalActionType, OnboardingRequest, RequestStatus, UserRole
from .conftest import login, _make_user
from .test_audit_fixes_2026_10_10 import TestSubmitServerSideChecks as _Helper
from .test_exports_more import _req, world  # noqa: F401  (world is a fixture)


class TestUanLength:
    def _try(self, client, db, app, suffix, uan):
        h = _Helper()
        user, req = h._world(db, suffix)
        req.form_data = dict(req.form_data, uan_number=uan)
        _db.session.commit()
        return h._submit(client, app, user, req)

    @pytest.mark.parametrize("uan", ["AB123456789", "AB12345678901", "1", "  AB123456789  "])
    def test_wrong_length_blocks_submit(self, client, db, app, uan):
        assert self._try(client, db, app, "u" + str(abs(hash(uan)) % 10 ** 6), uan) == RequestStatus.DRAFT

    def test_exactly_twelve_submits(self, client, db, app):
        assert self._try(client, db, app, "uok", "100123456789") == RequestStatus.PENDING_BH

    def test_form_input_enforces_twelve(self, client, db, app):
        from app.models import FormField, FieldType
        user = _make_user("UanForm", "uanform@t.com", UserRole.INITIATOR, db, companies=["RDC"])
        db.session.add(FormField(field_key="uan_number", field_label="UAN Number", field_type=FieldType.TEXT, step=1, sort_order=1))
        db.session.commit()
        with app.app_context():
            login(client, user.email)
            html = client.get("/requests/new?step=1", follow_redirects=True).get_data(as_text=True)
        assert 'name="uan_number"' in html and 'maxlength="12" minlength="12"' in html


class TestBhAndTrueinColumns:
    def test_columns_and_days(self, client, db, world):  # noqa: F811
        aid, ini = world
        r = _req(db, ini, "Timed Person")
        bh = _make_user("Col BH", "colbh@t.com", UserRole.BUSINESS_HEAD, db, companies=["RDC"])
        db.session.flush()
        db.session.add(ApprovalAction(request_id=r.id, actor_id=bh.id, action=ApprovalActionType.APPROVED,
                                      remark="ok", acted_at=datetime(2026, 10, 1, 10, 0)))
        r.truein_pushed_at = datetime(2026, 10, 3, 22, 0)          # 2.5 days later
        _req(db, ini, "Never Pushed")                              # no approval, no push -> blanks
        db.session.commit()
        login(client, "expadmin@t.com")
        ws = load_workbook(io.BytesIO(client.get("/exports/active-employees/download").data)).active
        headers = [c.value for c in ws[2]]
        for h in ("Business / Functional Head Approved On", "Pushed to Truein On",
                  "Days from Business Head Approval to Truein Push"):
            assert h in headers, h
        rows = {}
        for rr in (3, 4):
            vals = {headers[i]: c.value for i, c in enumerate(ws[rr])}
            rows[vals["Associate Name (as per Aadhaar)"]] = vals
        t = rows["Timed Person"]
        assert t["Business / Functional Head Approved On"] == "01/10/2026 10:00"
        assert t["Pushed to Truein On"] == "03/10/2026 22:00"
        assert t["Days from Business Head Approval to Truein Push"] == 2.5
        n = rows["Never Pushed"]
        assert not n["Business / Functional Head Approved On"] and not n["Pushed to Truein On"]
        assert not n["Days from Business Head Approval to Truein Push"]

    def test_preview_lists_the_new_columns(self, client, db, world):  # noqa: F811
        aid, ini = world
        _req(db, ini, "Prev")
        db.session.commit()
        login(client, "expadmin@t.com")
        cols = client.get("/exports/active-employees/preview").get_json()["columns"]
        assert "Days from Business Head Approval to Truein Push" in cols
