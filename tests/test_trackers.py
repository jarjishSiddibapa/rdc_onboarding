"""HR trackers (2026-10-29): stored Truein data, schedules (To / CC, daily / weekly / every 2 weeks / monthly),
the Business Head lookup, the attendance + regularization builders and mails, the run log, and access control."""
import datetime as dt
import os
from unittest import mock

import pytest
from flask import g

from app.extensions import db as _db
from app.models import (BusinessHeadRegion, ClusterNameMapping, PlantDvtMapping, TrackerAttendanceDay, TrackerEmployee,
                        TrackerFetchDay, TrackerPlantContact, TrackerRun, TrackerSchedule, UserRole)
from app.services import trackers as svc
from .conftest import _make_user, login

SITE = "RDC Concrete"
D = dt.date


def _employee(emp_id, name, site_point="MUM-Plant", manager="Mgr One", status="active", **kw):
    return TrackerEmployee(emp_id=emp_id, site_name=SITE, name=name, site_point=site_point, manager=manager,
                           manager_emp_id="900", manager_email="mgr@rdc.in", designation="Operator", category="Plant",
                           staff_type="Employee", status=status, joining_date=D(2020, 1, 1), added_on="2021-03-03", **kw)


def _day(emp_id, day, status="PR", sub="", **kw):
    if "REG" in sub and "approval_status" not in kw:
        kw["approval_status"] = "Approved"        # a real regularization; "-" would make it a plain attendance day
    return TrackerAttendanceDay(site_name=SITE, emp_id=emp_id, att_date=day, status=status, sub_status=sub,
                                source_day=day, **kw)


def _schedule(**kw):
    base = dict(name="Weekly", tracker="ATTENDANCE", enabled=True, frequency="WEEKLY", weekdays="0", hour=9, minute=0,
                to_list="a@rdc.in", min_regularizations=5, mail_max_rows=0, created_at=dt.datetime(2026, 10, 1))
    base.update(kw)
    return TrackerSchedule(**base)


@pytest.fixture()
def files(tmp_path):
    with mock.patch.object(svc, "files_dir", return_value=str(tmp_path / "tracker_files")):
        yield tmp_path / "tracker_files"


# ── Access ─────────────────────────────────────────────────────────────────────

PAGES = ["/trackers/", "/trackers/logs", "/trackers/data", "/trackers/settings", "/trackers/contacts",
         "/trackers/schedules/new"]


class TestAccess:
    @pytest.mark.parametrize("fixture", ["super_admin", "head_hr", "hr_manager"])
    def test_allowed_roles_open_every_page(self, request, client, db, fixture):
        user = request.getfixturevalue(fixture)
        login(client, user.email)
        for url in PAGES:
            assert client.get(url).status_code == 200, url

    @pytest.mark.parametrize("fixture", ["initiator", "business_head", "dr_bhoon"])
    def test_other_roles_are_refused_everywhere(self, request, client, db, fixture):
        user = request.getfixturevalue(fixture)
        login(client, user.email)
        for url in PAGES:
            assert client.get(url).status_code == 403, url
        for url in ("/trackers/send", "/trackers/refresh", "/trackers/schedules/new"):
            assert client.post(url, data={"tracker": "ATTENDANCE", "action": "send", "to": "a@b.com"}).status_code == 403

    def test_anonymous_is_sent_to_login(self, client, db):
        for url in PAGES:
            r = client.get(url)
            assert r.status_code in (301, 302, 401), url

    def test_menu_link_only_for_the_three_roles(self, client, db, super_admin, head_hr, hr_manager, business_head):
        for u, shown in ((super_admin, True), (head_hr, True), (hr_manager, True), (business_head, False)):
            g.pop("_login_user", None)          # one app context in tests: don't let the last user leak into this request
            c = client.application.test_client()
            login(c, u.email)
            g.pop("_login_user", None)
            assert ("/trackers/" in c.get("/dashboard", follow_redirects=True).get_data(as_text=True)) is shown, u.role


# ── Schedule rules ─────────────────────────────────────────────────────────────

class TestScheduleRules:
    def test_weekly_runs_only_on_its_day(self):
        s = _schedule(weekdays="0")                              # Monday
        assert svc.schedule_matches_date(s, D(2026, 11, 2))      # Monday
        assert not svc.schedule_matches_date(s, D(2026, 11, 3))

    def test_daily_on_picked_days_and_every_day_when_none_picked(self):
        s = _schedule(frequency="DAILY", weekdays="0,2,4")
        assert [svc.schedule_matches_date(s, D(2026, 11, n)) for n in range(2, 9)] == [True, False, True, False, True, False, False]
        assert all(svc.schedule_matches_date(_schedule(frequency="DAILY", weekdays=""), D(2026, 11, n)) for n in range(2, 9))

    def test_every_two_weeks_counts_from_the_anchor_week(self):
        s = _schedule(frequency="BIWEEKLY", weekdays="0", anchor_date=D(2026, 11, 4))   # a Wednesday in the week of Mon 2 Nov
        assert svc.schedule_matches_date(s, D(2026, 11, 2))
        assert not svc.schedule_matches_date(s, D(2026, 11, 9))
        assert svc.schedule_matches_date(s, D(2026, 11, 16))
        assert not svc.schedule_matches_date(s, D(2026, 10, 26))     # before the anchor week

    def test_monthly_dates_including_last_and_short_months(self):
        s = _schedule(frequency="MONTHLY", month_days="1,15,0")
        assert svc.schedule_matches_date(s, D(2026, 11, 1)) and svc.schedule_matches_date(s, D(2026, 11, 15))
        assert svc.schedule_matches_date(s, D(2026, 11, 30)) and not svc.schedule_matches_date(s, D(2026, 11, 29))
        thirty_first = _schedule(frequency="MONTHLY", month_days="31")
        assert svc.schedule_matches_date(thirty_first, D(2026, 2, 28))       # February has no 31st: its last day
        assert not svc.schedule_matches_date(thirty_first, D(2026, 2, 27))

    def test_start_and_stop_dates(self):
        s = _schedule(weekdays="0", active_from=D(2026, 11, 9), active_until=D(2026, 11, 16))
        assert [svc.schedule_matches_date(s, D(2026, 11, n)) for n in (2, 9, 16, 23)] == [False, True, True, False]

    def test_plain_words(self):
        assert svc.describe_schedule(_schedule(weekdays="0")) == "Every Monday at 09:00"
        assert svc.describe_schedule(_schedule(frequency="DAILY", weekdays="0,3", hour=8, minute=30)) == "Every Monday and Thursday at 08:30"
        assert svc.describe_schedule(_schedule(frequency="DAILY", weekdays="")) == "Every day at 09:00"
        assert "Every 2 weeks on Friday" in svc.describe_schedule(_schedule(frequency="BIWEEKLY", weekdays="4", anchor_date=D(2026, 11, 2)))
        assert svc.describe_schedule(_schedule(frequency="MONTHLY", month_days="1,0")) == "Monthly on 1st and the last day at 09:00"

    def test_next_run(self):
        s = _schedule(weekdays="0")
        assert svc.next_run(s, dt.datetime(2026, 11, 2, 8, 0)) == dt.datetime(2026, 11, 2, 9, 0)      # later today
        assert svc.next_run(s, dt.datetime(2026, 11, 2, 10, 0)) == dt.datetime(2026, 11, 9, 9, 0)     # next week
        assert svc.next_run(_schedule(enabled=False), dt.datetime(2026, 11, 2, 8, 0)) is None
        assert svc.next_run(_schedule(to_list=""), dt.datetime(2026, 11, 2, 8, 0)) is None


class TestDueNow:
    def _persist(self, db, **kw):
        s = _schedule(**kw)
        db.session.add(s)
        db.session.commit()
        return s

    def _run(self, db, s, minute, status):
        r = TrackerRun(schedule_id=s.id, tracker="ATTENDANCE", triggered_by="schedule", status=status,
                       started_at=dt.datetime(2026, 11, 2, 9, minute))
        db.session.add(r)
        db.session.commit()

    NOW = dt.datetime(2026, 11, 2, 10, 0)

    def test_due_after_its_time_on_a_matching_day(self, db):
        s = self._persist(db)
        assert svc.due_now(s, dt.datetime(2026, 11, 2, 8, 59)) is False
        assert svc.due_now(s, dt.datetime(2026, 11, 2, 9, 0)) is True
        assert svc.due_now(s, dt.datetime(2026, 11, 3, 9, 30)) is False        # Tuesday

    def test_off_or_no_recipient_is_never_due(self, db):
        assert svc.due_now(self._persist(db, enabled=False), self.NOW) is False
        assert svc.due_now(self._persist(db, name="b", to_list=""), self.NOW) is False

    def test_not_due_twice_in_a_day(self, db):
        s = self._persist(db)
        self._run(db, s, 1, "success")
        assert svc.due_now(s, self.NOW) is False

    def test_failed_runs_retry_after_30_minutes_up_to_three_times(self, db):
        s = self._persist(db)
        self._run(db, s, 1, "failed")
        assert svc.due_now(s, dt.datetime(2026, 11, 2, 9, 20)) is False
        assert svc.due_now(s, dt.datetime(2026, 11, 2, 9, 40)) is True
        self._run(db, s, 41, "failed")
        self._run(db, s, 50, "failed")
        assert svc.due_now(s, dt.datetime(2026, 11, 2, 18, 0)) is False


# ── Stored Truein data ─────────────────────────────────────────────────────────

class TestStoredData:
    def test_a_later_fetch_overwrites_and_an_older_one_does_not(self, db):
        svc.apply_daily_rows(SITE, D(2025, 3, 3), [{"emp_id": "1", "attendanceDate": "2025-03-03", "attendanceStatus": "AB"}], D(2025, 3, 1))
        row = TrackerAttendanceDay.query.one()
        assert (row.status, row.source_day) == ("AB", D(2025, 3, 3))
        # day 10's call reports that day 3 was regularised -> overwritten
        svc.apply_daily_rows(SITE, D(2025, 3, 10), [{"emp_id": "1", "attendanceDate": "2025-03-03", "attendanceStatus": "PR",
                                                     "subStatus": "REG"}], D(2025, 3, 1))
        db.session.commit()
        row = TrackerAttendanceDay.query.one()
        assert (row.status, row.sub_status, row.source_day) == ("PR", "REG", D(2025, 3, 10))
        # re-pulling the older day must not undo it
        svc.apply_daily_rows(SITE, D(2025, 3, 4), [{"emp_id": "1", "attendanceDate": "2025-03-03", "attendanceStatus": "AB"}], D(2025, 3, 1))
        db.session.commit()
        assert TrackerAttendanceDay.query.one().status == "PR"

    def test_rows_before_tracking_began_are_ignored(self, db):
        n = svc.apply_daily_rows(SITE, D(2025, 3, 5), [{"emp_id": "1", "attendanceDate": "2025-02-27", "attendanceStatus": "AB"}], D(2025, 3, 1))
        assert n == 0 and TrackerAttendanceDay.query.count() == 0

    def test_last_row_for_the_same_employee_and_date_wins(self, db):
        rows = [{"emp_id": "1", "attendanceDate": "2025-03-03", "attendanceStatus": "AB"},
                {"emp_id": "1", "attendanceDate": "2025-03-03", "attendanceStatus": "pr", "workedHrs": "480",
                 "firstInTime": "2025-03-03 09:00:00"}]
        svc.apply_daily_rows(SITE, D(2025, 3, 3), rows, D(2025, 3, 1))
        r = TrackerAttendanceDay.query.one()
        assert r.status == "PR" and r.worked_minutes == 480 and r.first_in == dt.datetime(2025, 3, 3, 9, 0)

    def test_only_days_not_stored_yet_are_pulled(self, db):
        calls = []

        def fake(day, site):
            calls.append(day)
            return [{"emp_id": "1", "attendanceDate": day.isoformat(), "attendanceStatus": "PR"}]
        with mock.patch("app.integrations.truein.fetch_daily_log", side_effect=fake):
            assert svc.sync_days(D(2025, 3, 1), D(2025, 3, 3)) == 3
            assert svc.sync_days(D(2025, 3, 1), D(2025, 3, 3)) == 0              # nothing new -> no Truein call
            assert svc.sync_days(D(2025, 3, 1), D(2025, 3, 4)) == 1              # one new day
        assert calls == [D(2025, 3, 1), D(2025, 3, 2), D(2025, 3, 3), D(2025, 3, 4)]
        assert TrackerFetchDay.query.filter_by(is_final=True).count() == 4
        assert TrackerAttendanceDay.query.count() == 4

    def test_a_day_pulled_before_it_ended_is_pulled_again(self, db):
        today = svc.now_ist().date()
        with mock.patch("app.integrations.truein.fetch_daily_log", return_value=[]) as f:
            svc.sync_days(today, today)
            assert TrackerFetchDay.query.one().is_final is False
            svc.sync_days(today, today)
            assert f.call_count == 2

    def test_employees_are_stored_updated_and_retired(self, db):
        raw = [{"empId": "1", "name": "A One", "site_name": SITE, "status": "active", "sub_status": "x", "sub_site": "MUM-Plant",
                "manager": "Boss", "manager_emp_id": "9", "joining_date": "2020-05-01", "designation": "Operator"},
               {"empId": "9", "name": "Boss", "site_name": SITE, "status": "active", "email": "boss@rdc.in"},
               {"empId": "2", "name": "Other Site", "site_name": "RDC Drivers", "status": "active"}]
        with mock.patch("app.integrations.truein.get_cached_employees_if_warm", return_value=raw):
            assert svc.sync_employees(force=False) == 2
        a = _db.session.get(TrackerEmployee, "1")
        assert (a.name, a.site_point, a.manager_email, a.joining_date, a.status) == ("A One", "MUM-Plant", "boss@rdc.in", D(2020, 5, 1), "active")
        assert _db.session.get(TrackerEmployee, "2") is None                       # other site is not tracked
        assert svc.sync_employees() is None                                 # still fresh: nothing pulled
        raw2 = [dict(raw[1])]                                               # employee 1 gone from Truein's list
        with mock.patch("app.integrations.truein._fetch_all_employees_raw", return_value=raw2):
            svc.sync_employees(force=True)
        assert _db.session.get(TrackerEmployee, "1").status == "inactive"


# ── Business Head lookup ───────────────────────────────────────────────────────

class TestPlantContacts:
    def _region_setup(self, db):
        bh = _make_user("Region BH", "rbh@t.com", UserRole.BUSINESS_HEAD, db, companies=["RDC"])
        cluster = ClusterNameMapping(canonical_cluster_name="WESTVILLE")
        db.session.add(cluster)
        db.session.flush()
        db.session.add_all([BusinessHeadRegion(business_head_id=bh.id, cluster_id=cluster.id),
                            PlantDvtMapping(plant_location_name="MUM-Plant", truein_sub_site="MUM - Plant", cluster_id=cluster.id)])
        db.session.commit()
        return bh

    def test_business_head_comes_from_the_apps_region_mapping(self, db):
        self._region_setup(db)
        bh, _mgr, source = svc.PlantContacts().lookup("MUM - Plant")
        assert (bh, source) == ("Region BH", "App regions")

    def test_admin_override_wins_then_regions_then_sample_list(self, db):
        self._region_setup(db)
        db.session.add(TrackerPlantContact(plant_key=svc.norm_key("MUM-Plant"), plant_name="MUM-Plant", bh_name="Chosen BH",
                                           manager_email="pm@rdc.in"))
        db.session.commit()
        assert svc.PlantContacts().lookup("MUM-Plant") == ("Chosen BH", "pm@rdc.in", "Admin")
        with mock.patch("app.services.tracker_contacts.PLANT_CONTACTS", {"Seed-Only Plant": ("Seed BH", "seed@example.com")}):
            assert svc.PlantContacts().lookup("Seed-Only Plant")[0::2] == ("Seed BH", "Sample list")   # in the seed list only
        assert svc.PlantContacts().lookup("Nowhere Plant") == ("", "", "-")

    def test_inactive_business_head_is_not_shown(self, db):
        bh = self._region_setup(db)
        bh.is_active = False
        db.session.commit()
        assert svc.PlantContacts().lookup("MUM-Plant")[2] == "-"


# ── Builders and mails ─────────────────────────────────────────────────────────

class TestBuilders:
    FIRST, THROUGH = D(2026, 11, 1), D(2026, 11, 4)

    def _data(self, db):
        db.session.add_all([_employee("1", "Alice A"), _employee("2", "Bob B"),
                            _employee("3", "Gone G", status="inactive"), _employee("4", "Head H", site_point="Head Office")])
        for i, code in enumerate(["PR", "PR", "AB", "WO"]):
            db.session.add(_day("1", self.FIRST + dt.timedelta(days=i), code))
        for i, (code, sub) in enumerate([("PR", ""), ("AL", "LV(LWP)"), ("PR", ""), ("FO", "")]):
            db.session.add(_day("2", self.FIRST + dt.timedelta(days=i), code, sub))
        db.session.commit()
        return svc.load_roster(SITE), svc.load_rows(SITE, self.FIRST, self.THROUGH)

    def test_attendance_totals_and_plant_row(self, db):
        roster, rows = self._data(db)
        assert set(roster) == {"1", "2", "4"}                                       # inactive employee left out
        data = svc.build_attendance(roster, rows, self.FIRST, self.THROUGH, svc.PlantContacts())
        assert [p["plant"] for p in data["plants"]] == ["MUM-Plant"]                # Head Office is not a plant
        r = data["plants"][0]
        assert (r["count"], r["pr_days"], r["ab_days"], r["lwp_days"]) == (2, 5, 2, 1)
        head, mail_rows = svc.attendance_mail_table(data)
        assert head == ["Plant Name", "Count of Employees", "PR %", "AB %", "LWP %", "BH"]
        assert mail_rows[0][:5] == ["MUM-Plant", 2, "63%", "25%", "13%"]

    def test_regularization_is_reg_substatus_except_pending_and_rejected(self, db):
        db.session.add_all([_employee("1", "Alice A"), _employee("2", "Bob B")])
        for i in range(5):
            db.session.add(_day("1", D(2026, 11, 1 + i), "PR", "REG", approval_status="-"))   # approval column is ignored
        db.session.add_all([_day("1", D(2026, 11, 8), "PND", "REG"), _day("1", D(2026, 11, 9), "RJT", "REG"),
                            _day("2", D(2026, 11, 1), "PR", "REG,POH"), _day("2", D(2026, 11, 2), "PR", "")])
        db.session.commit()
        roster, rows = svc.load_roster(SITE), svc.load_rows(SITE, D(2026, 11, 1), D(2026, 11, 10))
        data = svc.build_regularization(roster, rows, svc.PlantContacts())
        assert [(r["id"], r["count"]) for r in data["summary"]] == [("1", 5), ("2", 1)]
        head, mail_rows = svc.regularization_mail_table(data, 5)
        assert head[-2:] == ["Manager", "BH"] and [r[0] for r in mail_rows] == ["1"]
        assert mail_rows[0][5] == "Mgr One"

    def test_every_qualifying_employee_is_in_the_mail_and_it_stays_under_the_gmail_limit(self):
        n = 553
        rows = [[f"{3000000 + i}", f"Employee Number {i}", "Field Technician", "NCR-Gurgaon Kherki", 5 + i % 20,
                 "Manager Name Here", "Business Head"] for i in range(n)]
        head = ["Employee Code", "Name", "Designation", "Site Point", "No of Regularisation", "Manager", "BH"]
        settings = mock.Mock(signature="RDC HR Suite", from_name="RDC HR Team")
        with mock.patch("builtins.open", mock.mock_open(read_data=b"x")):
            msg, body = svc.build_message(settings, "no-reply@rdc.in", "S", "Intro", head, rows, ["a@b.com"], [],
                                          "x.xlsx", "x.xlsx")
        assert f"Employee Number {n - 1}" in body and "Employee Number 0<" in body       # first and last row both present
        assert len(body.encode()) < svc.GMAIL_CLIP_BYTES
        assert "color:#ff0000" not in body and "red" not in body.lower()                 # all text black
        assert "color:#000" in body
        assert "RDC HR Suite" in body

    def test_names_from_truein_are_escaped_in_the_mail(self):
        out = svc.html_table(["A"], [["<script>alert(1)</script>"]])
        assert "<script>" not in out and "&lt;script&gt;" in out

    def test_small_tables_keep_all_end_tags(self):
        assert svc.html_table(["A"], [["x"]], lean=False).count("</td>") == 1
        assert "</td>" not in svc.html_table(["A"], [["x"]], lean=True)


# ── Running a tracker end to end ───────────────────────────────────────────────

class TestRunTracker:
    @pytest.fixture()
    def stored(self, db):
        db.session.add_all([_employee("1", "Alice A"), _employee("2", "Bob B")])
        for i in range(6):
            db.session.add(_day("1", D(2026, 11, 1 + i), "PR", "REG"))
            db.session.add(_day("2", D(2026, 11, 1 + i), "PR"))
        db.session.commit()

    def _run(self, app, tracker, **kw):
        sent = []
        with mock.patch.object(svc, "sync_employees", return_value=None), \
                mock.patch.object(svc, "sync_days", return_value=0), \
                mock.patch.object(svc, "smtp_settings", return_value=({"server": "x"}, "no-reply@rdc.in")), \
                mock.patch.object(svc, "send_message", side_effect=lambda cfg, msg, rcpt: sent.append((msg, rcpt))):
            run_id = svc.run_tracker(app, tracker, as_of=D(2026, 11, 7), **kw)
        return run_id, sent

    def test_scheduled_run_sends_to_the_schedules_to_and_cc(self, app, db, stored, files):
        s = _schedule(tracker="REGULARIZATION", to_list="a@rdc.in, b@rdc.in", cc_list="c@rdc.in; d@rdc.in", min_regularizations=5)
        db.session.add(s)
        db.session.commit()
        run_id, sent = self._run(app, "REGULARIZATION", schedule_id=s.id, triggered_by="schedule")
        run = _db.session.get(TrackerRun, run_id)
        assert (run.status, run.mail_status) == ("success", "sent")
        assert run.to_list == "a@rdc.in, b@rdc.in" and run.cc_list == "c@rdc.in, d@rdc.in"
        assert sent[0][1] == ["a@rdc.in", "b@rdc.in", "c@rdc.in", "d@rdc.in"]
        msg = sent[0][0]
        assert msg["Subject"] == "Teamlease Regularization Tracker as on 7th November'26"
        assert msg["Cc"] == "c@rdc.in, d@rdc.in"
        assert [p.get_filename() for p in msg.iter_attachments()] == ["Regularisation Tracker as of 7th November 2026.xlsx"]
        assert os.path.isfile(run.file_path) and run.rows_in_mail == 1 and run.total_rows == 1
        assert (run.period_from, run.period_to) == (D(2026, 11, 1), D(2026, 11, 6))

    def test_attendance_attachment_and_subject(self, app, db, stored, files):
        run_id, sent = self._run(app, "ATTENDANCE", to=["x@rdc.in"], cc=[], triggered_by="manual")
        msg = sent[0][0]
        assert msg["Subject"] == "Teamlease Attendance Tracker as of 7th November 26"
        assert [p.get_filename() for p in msg.iter_attachments()] == ["Attendance tracker - 7th November'26.xlsx"]
        import openpyxl
        wb = openpyxl.load_workbook(_db.session.get(TrackerRun, run_id).file_path)
        assert wb.sheetnames == ["Main", "Tracker"]

    def test_build_only_sends_nothing(self, app, db, stored, files):
        run_id, sent = self._run(app, "ATTENDANCE", to=[], cc=[], send=False)
        run = _db.session.get(TrackerRun, run_id)
        assert sent == [] and (run.status, run.mail_status) == ("success", "not_sent") and os.path.isfile(run.file_path)

    def test_failed_mail_is_logged_not_raised(self, app, db, stored, files):
        with mock.patch.object(svc, "sync_employees", return_value=None), mock.patch.object(svc, "sync_days", return_value=0), \
                mock.patch.object(svc, "smtp_settings", return_value=({}, "no-reply@rdc.in")), \
                mock.patch.object(svc, "send_message", side_effect=OSError("smtp down")):
            run_id = svc.run_tracker(app, "ATTENDANCE", as_of=D(2026, 11, 7), to=["x@rdc.in"], cc=[])
        run = _db.session.get(TrackerRun, run_id)
        assert run.status == "failed" and run.mail_status == "failed" and "smtp down" in run.message

    def test_no_stored_data_is_a_clear_failure(self, app, db, files):
        run_id, sent = self._run(app, "ATTENDANCE", to=["x@rdc.in"], cc=[])
        run = _db.session.get(TrackerRun, run_id)
        assert run.status == "failed" and sent == [] and "No active employees" in run.message

    def test_only_one_run_at_a_time(self, app, db, stored, files):
        assert svc._run_lock.acquire(blocking=False)
        try:
            assert svc.run_tracker(app, "ATTENDANCE", as_of=D(2026, 11, 7), to=["x@rdc.in"]) is None
        finally:
            svc._run_lock.release()

    def test_data_refresh_run_is_logged(self, app, db):
        with mock.patch.object(svc, "sync_employees", return_value=7), mock.patch.object(svc, "sync_days", return_value=3):
            run_id = svc.run_data_sync(app, "manual")
        run = _db.session.get(TrackerRun, run_id)
        assert (run.tracker, run.status, run.days_fetched, run.employees_count) == ("DATA_SYNC", "success", 3, 7)

    def test_old_files_are_removed_but_the_log_row_stays(self, app, db, stored, files):
        run_id, _ = self._run(app, "ATTENDANCE", to=["x@rdc.in"], cc=[])
        run = _db.session.get(TrackerRun, run_id)
        run.started_at = svc.now_ist() - dt.timedelta(days=200)
        db.session.commit()
        assert svc.apply_retention() == 1
        assert not os.path.exists(run.file_path) and _db.session.get(TrackerRun, run_id).is_deleted


# ── Screens ────────────────────────────────────────────────────────────────────

FORM = {"name": "Monday attendance", "tracker": "ATTENDANCE", "frequency": "WEEKLY", "weekdays": ["0"], "time": "09:30",
        "to_list": "a@rdc.in, b@rdc.in", "cc_list": "c@rdc.in", "enabled": "1", "min_regularizations": "5", "mail_max_rows": "0"}


@pytest.fixture()
def hr(client, db, hr_manager):
    login(client, hr_manager.email)
    return client


class TestScheduleScreens:
    def test_create_schedule_with_to_and_cc(self, hr, db):
        r = hr.post("/trackers/schedules/new", data=FORM, follow_redirects=True)
        assert r.status_code == 200 and b"Schedule saved" in r.data
        s = TrackerSchedule.query.one()
        assert (s.name, s.tracker, s.frequency, s.weekdays, s.hour, s.minute, s.enabled) == (
            "Monday attendance", "ATTENDANCE", "WEEKLY", "0", 9, 30, True)
        assert s.to_list == "a@rdc.in, b@rdc.in" and s.cc_list == "c@rdc.in"
        assert b"Every Monday at 09:30" in hr.get("/trackers/").data

    def test_every_frequency_can_be_saved(self, hr, db):
        hr.post("/trackers/schedules/new", data={**FORM, "name": "d", "frequency": "DAILY", "weekdays": ["0", "2", "4"]})
        hr.post("/trackers/schedules/new", data={**FORM, "name": "b", "frequency": "BIWEEKLY", "weekdays": ["4"],
                                                 "anchor_date": "2026-11-06"})
        hr.post("/trackers/schedules/new", data={**FORM, "name": "m", "frequency": "MONTHLY", "month_days": "1, 15, last"})
        s = {x.name: x for x in TrackerSchedule.query.all()}
        assert s["d"].weekdays == "0,2,4" and s["b"].anchor_date == D(2026, 11, 6) and s["m"].month_days == "0,1,15"

    @pytest.mark.parametrize("change,message", [
        ({"name": ""}, b"Give the schedule a name"),
        ({"weekdays": []}, b"Pick the day of the week"),
        ({"to_list": "not-an-email"}, b"look wrong"),
        ({"to_list": ""}, b"at least one address in To"),
        ({"time": "25:99"}, b"HH:MM"),
        ({"frequency": "MONTHLY", "month_days": "40"}, b"1-31"),
        ({"mail_max_rows": "5"}, b"0 (all) or 10-5000"),
    ])
    def test_bad_input_is_refused_with_a_message(self, hr, db, change, message):
        r = hr.post("/trackers/schedules/new", data={**FORM, **change})
        assert r.status_code == 200 and message in r.data and TrackerSchedule.query.count() == 0

    def test_edit_toggle_delete(self, hr, db):
        hr.post("/trackers/schedules/new", data=FORM)
        sid = TrackerSchedule.query.one().id
        hr.post(f"/trackers/schedules/{sid}/edit", data={**FORM, "frequency": "DAILY", "weekdays": ["1"], "to_list": "z@rdc.in", "cc_list": ""})
        s = _db.session.get(TrackerSchedule, sid)
        assert (s.frequency, s.weekdays, s.to_list, s.cc_list) == ("DAILY", "1", "z@rdc.in", None)
        hr.post(f"/trackers/schedules/{sid}/toggle")
        assert _db.session.get(TrackerSchedule, sid).enabled is False
        hr.post(f"/trackers/schedules/{sid}/toggle")
        assert _db.session.get(TrackerSchedule, sid).enabled is True
        hr.post(f"/trackers/schedules/{sid}/delete")
        assert TrackerSchedule.query.count() == 0

    def test_cannot_turn_on_a_schedule_with_nobody_to_send_to(self, hr, db):
        hr.post("/trackers/schedules/new", data={**FORM, "enabled": "", "to_list": ""})
        s = TrackerSchedule.query.one()
        hr.post(f"/trackers/schedules/{s.id}/toggle")
        assert _db.session.get(TrackerSchedule, s.id).enabled is False

    def test_changes_are_audited(self, hr, db):
        from app.models import AuditLog
        hr.post("/trackers/schedules/new", data=FORM)
        assert AuditLog.query.filter_by(action_type="TRACKER_SCHEDULE_CREATED").count() == 1


class TestSendNowScreen:
    def _post(self, hr, **data):
        with mock.patch.object(svc, "start_in_background") as start:
            r = hr.post("/trackers/send", data=data)
        return r, start

    def test_send_goes_to_the_typed_to_and_cc(self, hr, db):
        r, start = self._post(hr, tracker="REGULARIZATION", action="send", to="a@rdc.in, b@rdc.in", cc="c@rdc.in")
        kw = start.call_args.kwargs
        assert start.call_args.args[0] is svc.run_tracker and start.call_args.args[2] == "REGULARIZATION"
        assert (kw["to"], kw["cc"], kw["send"], kw["triggered_by"]) == (["a@rdc.in", "b@rdc.in"], ["c@rdc.in"], True, "manual")

    def test_test_send_goes_only_to_me(self, hr, db, hr_manager):
        _r, start = self._post(hr, tracker="ATTENDANCE", action="test", to="a@rdc.in", cc="b@rdc.in")
        kw = start.call_args.kwargs
        assert (kw["to"], kw["cc"], kw["send"], kw["triggered_by"]) == ([hr_manager.email], [], True, "test")

    def test_build_only_does_not_send(self, hr, db):
        _r, start = self._post(hr, tracker="ATTENDANCE", action="build", to="a@rdc.in")
        kw = start.call_args.kwargs
        assert kw["send"] is False and kw["to"] == []

    def test_bad_requests_start_nothing(self, hr, db):
        for data in ({"tracker": "NOPE", "action": "send", "to": "a@rdc.in"},
                     {"tracker": "ATTENDANCE", "action": "send", "to": ""},
                     {"tracker": "ATTENDANCE", "action": "send", "to": "bad address"}):
            _r, start = self._post(hr, **data)
            start.assert_not_called()

    def test_schedule_run_now_uses_the_schedules_recipients(self, hr, db):
        hr.post("/trackers/schedules/new", data=FORM)
        sid = TrackerSchedule.query.one().id
        with mock.patch.object(svc, "start_in_background") as start:
            hr.post(f"/trackers/schedules/{sid}/run")
        kw = start.call_args.kwargs
        assert (kw["schedule_id"], kw["to"], kw["cc"], kw["send"]) == (sid, ["a@rdc.in", "b@rdc.in"], ["c@rdc.in"], True)

    def test_nothing_starts_while_a_run_is_in_progress(self, hr, db):
        db.session.add(TrackerRun(tracker="ATTENDANCE", status="running", started_at=svc.now_ist()))
        db.session.commit()
        _r, start = self._post(hr, tracker="ATTENDANCE", action="send", to="a@rdc.in")
        start.assert_not_called()


class TestLogScreens:
    def _run(self, db, files, **kw):
        files.mkdir(parents=True, exist_ok=True)
        xlsx, html = files / "t.xlsx", files / "t.html"
        xlsx.write_bytes(b"PK-fake")
        html.write_text("<table><tr><td>Mail body</td></tr></table>", encoding="utf-8")
        run = TrackerRun(tracker="ATTENDANCE", triggered_by="schedule", status="success", mail_status="sent",
                         subject="Subj", to_list="a@rdc.in", cc_list="b@rdc.in", attachment_name="Att.xlsx",
                         file_path=str(xlsx), preview_path=str(html), started_at=dt.datetime(2026, 11, 2, 9, 0),
                         schedule_name="Weekly", **kw)
        db.session.add(run)
        db.session.commit()
        return run

    def test_log_lists_and_filters_runs(self, hr, db, files):
        run = self._run(db, files)
        db.session.add(TrackerRun(tracker="REGULARIZATION", triggered_by="manual", status="failed", message="boom",
                                  started_at=dt.datetime(2026, 11, 3, 9, 0)))
        db.session.commit()
        page = hr.get("/trackers/logs").get_data(as_text=True)
        assert "Weekly" in page and "boom" in page
        only_att = hr.get("/trackers/logs?tracker=ATTENDANCE").get_data(as_text=True)
        assert "Weekly" in only_att and "boom" not in only_att
        assert "boom" not in hr.get("/trackers/logs?status=success").get_data(as_text=True)
        assert "Weekly" not in hr.get("/trackers/logs?date_from=2026-11-03").get_data(as_text=True)
        detail = hr.get(f"/trackers/logs/{run.id}").get_data(as_text=True)
        assert "a@rdc.in" in detail and "Att.xlsx" in detail and "Download the Excel" in detail

    def test_file_download_and_sandboxed_preview(self, hr, db, files):
        run = self._run(db, files)
        r = hr.get(f"/trackers/logs/{run.id}/file")
        assert r.status_code == 200 and r.data == b"PK-fake" and "Att.xlsx" in r.headers["Content-Disposition"]
        p = hr.get(f"/trackers/logs/{run.id}/preview")
        assert b"Mail body" in p.data and p.headers["Cache-Control"] == "no-store"
        assert b"sandbox" in hr.get(f"/trackers/logs/{run.id}").data          # shown inside a sandboxed frame

    def test_a_file_outside_the_tracker_folder_is_never_served(self, hr, db, files, tmp_path):
        secret = tmp_path / "secret.txt"
        secret.write_text("secret")
        run = self._run(db, files)
        run.file_path = run.preview_path = str(secret)
        db.session.commit()
        assert hr.get(f"/trackers/logs/{run.id}/file").status_code == 302
        assert hr.get(f"/trackers/logs/{run.id}/preview").status_code == 404


class TestDataScreens:
    def test_stored_attendance_is_browsable_by_month(self, hr, db):
        db.session.add_all([_employee("1", "Alice Anand"), _employee("2", "Bob Bose", site_point="GOA-Plant")])
        for d in (D(2026, 11, 1), D(2026, 11, 2)):
            db.session.add(TrackerFetchDay(site_name=SITE, log_date=d, row_count=2, is_final=True))
        db.session.add_all([_day("1", D(2026, 11, 1), "PR"), _day("1", D(2026, 11, 2), "AB"),
                            _day("2", D(2026, 11, 1), "PR", "REG", user_comment="forgot to punch")])
        db.session.commit()
        page = hr.get("/trackers/data").get_data(as_text=True)
        assert "Alice Anand" in page and "Bob Bose" in page and "November 2026" in page
        assert "Alice Anand" not in hr.get("/trackers/data?plant=GOA-Plant").get_data(as_text=True)
        assert "Bob Bose" not in hr.get("/trackers/data?q=anand").get_data(as_text=True)
        regs = hr.get("/trackers/data?view=regularization").get_data(as_text=True)
        assert "Bob Bose" in regs and "forgot to punch" in regs and "Alice Anand" not in regs

    def test_empty_state(self, hr, db):
        assert b"Nothing is stored yet" in hr.get("/trackers/data").data


class TestSettingsAndContacts:
    def test_settings_are_saved(self, hr, db):
        r = hr.post("/trackers/settings", data={"sync_enabled": "1", "sync_time": "04:15", "employee_refresh_hours": "12",
                                                "site_name": "RDC Concrete", "file_keep_days": "30",
                                                "from_name": "HR Desk", "signature": "RDC HR Suite"}, follow_redirects=True)
        assert b"Settings saved" in r.data
        s = svc.get_settings()
        assert (s.sync_hour, s.sync_minute, s.employee_refresh_hours, s.file_keep_days, s.from_name) == (4, 15, 12, 30, "HR Desk")

    def test_bad_settings_are_refused(self, hr, db):
        r = hr.post("/trackers/settings", data={"sync_time": "99:99", "site_name": "", "from_name": "x"})
        assert b"HH:MM" in r.data and b"site name cannot be blank" in r.data

    def test_contact_override_saved_and_cleared(self, hr, db):
        db.session.add(_employee("1", "Alice A", site_point="MUM-Plant"))
        db.session.commit()
        hr.post("/trackers/contacts", data={"bh_0": "Typed BH", "mgr_0": "pm@rdc.in"})
        c = TrackerPlantContact.query.one()
        assert (c.bh_name, c.manager_email) == ("Typed BH", "pm@rdc.in")
        assert b"Typed BH" in hr.get("/trackers/contacts").data
        hr.post("/trackers/contacts", data={"bh_0": "", "mgr_0": ""})
        assert TrackerPlantContact.query.count() == 0

    def test_invalid_manager_email_is_refused(self, hr, db):
        db.session.add(_employee("1", "Alice A", site_point="MUM-Plant"))
        db.session.commit()
        hr.post("/trackers/contacts", data={"bh_0": "X", "mgr_0": "nope"})
        assert TrackerPlantContact.query.count() == 0
