"""
HR trackers - Attendance (absenteeism) tracker and Regularization tracker (2026-10-29).

Both are built from Truein data that is KEPT in this database, so nothing is fetched twice:
  * tracker_employees        the latest copy of the Truein employee master (active + inactive)
  * tracker_attendance_days  one row per employee per attendance date (the latest Truein record)
  * tracker_fetch_days       which Truein days have been pulled; a day pulled after it ended is final

A run first brings that data up to date (only days not yet stored are pulled - Truein allows one call a
minute, so a cold month is ~35 minutes and every later run is a few seconds), then builds the Excel
attachment and the mail from the stored rows and e-mails them. The Business Head of a plant comes from the
hiring app's own region mapping (Business Head <-> region <-> plant), with the admin's Plant contacts page and
the old sample list as fallbacks.

Runs are logged (tracker_runs), scheduled from Trackers -> Schedules (tracker_schedules: To / CC, daily /
weekly / every 2 weeks / monthly, days, time) and can be started by hand. Only SUPER_ADMIN, HEAD_HR and
HR_MANAGER can reach any of it (see app/trackers/routes.py).
"""
import calendar
import collections
import datetime as dt
import html
import os
import re
import smtplib
import sys
import threading
import time
from contextlib import contextmanager
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from app.timeutil import now_ist

ATTENDANCE = "ATTENDANCE"
REGULARIZATION = "REGULARIZATION"
DATA_SYNC = "DATA_SYNC"
TRACKER_LABELS = {ATTENDANCE: "Attendance tracker", REGULARIZATION: "Regularization tracker", DATA_SYNC: "Data refresh"}
FREQUENCIES = [("DAILY", "Daily (on the days I pick)"), ("WEEKLY", "Weekly"), ("BIWEEKLY", "Every 2 weeks"),
               ("MONTHLY", "Monthly (on the dates I pick)")]
WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]

TRACKER_LABEL = "Teamlease"                    # first word of both subjects
SALUTATION = "Dear Sir,"
ATTENDANCE_INTRO = "Please refer to the attendance tracker below for TeamLease employees as of {date}."
REGULARIZATION_INTRO = "Please refer to the regularization tracker below as on {date}."
# Truein "category" values that are not a real location (same list the hiring app ignores):
JUNK_CATEGORIES = {"on roll", "onroll", "other", "1st", "2nd"}
# Site points that are not plants: left out of the plant tracker (still in the employee sheet).
NON_PLANT_SITE_POINTS = {"head office", "ho team"}
# Attendance colour bands on the plant tracker (PR %):  <= RED red, <= YELLOW yellow, else green
PR_RED_UP_TO = 0.85
PR_YELLOW_UP_TO = 0.95
DEFAULT_MIN_REGULARIZATIONS = 5
DEFAULT_MAIL_MAX_ROWS = 0              # 0 = every employee at/above the threshold is in the mail body (a schedule can cap it)
GMAIL_CLIP_BYTES = 102_000             # Gmail cuts a mail's HTML off beyond ~102 KB ("[Message clipped]")
LEAN_BODY_BYTES = 95_000               # above this the table drops its optional end tags to stay under that

# Which bucket each Truein day-status falls in. PR/AB/LWP are what the tracker reports:
#   PR  = counted as present (weekly off, holidays and approved leave count as present, like the
#         manual tracker)   AB = absent (a missed punch-out "FO" is absent)   LWP = leave without pay
# A status that is not listed here is counted as absent and shown in the run log so it is noticed.
STATUS_BUCKET = {
    "PR": "PR", "WO": "PR", "POW": "PR", "POH": "PR", "PH": "PR", "NA": "PR",
    "AL": "PR", "CL": "PR", "COMP OFF": "PR", "HD": "PR",
    "AB": "AB", "FO": "AB",
    "LWP": "LWP",
}

_POLL_S = 30
_MAX_FAILED_PER_DAY = 3
_RETRY_AFTER = dt.timedelta(minutes=30)
_LOCK_NAME = "rdc_hr_trackers"
_started = False
_lock = threading.Lock()
_run_lock = threading.Lock()           # in-process guard (the MySQL advisory lock covers other processes)

THIN = Side(style="thin", color="000000")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center")
CENTER_WRAP = Alignment(horizontal="center", vertical="center", wrap_text=True)


# ── Small helpers ──────────────────────────────────────────────────────────────

def project_root():
    from flask import current_app
    return os.path.abspath(os.path.join(current_app.root_path, os.pardir))


def files_dir():
    return os.path.join(project_root(), "tracker_files")


def ordinal(n):
    return f"{n}{'th' if 10 <= n % 100 <= 20 else {1: 'st', 2: 'nd', 3: 'rd'}.get(n % 10, 'th')}"


def norm_key(text):
    return re.sub(r"[\s\-_]+", "", str(text or "")).lower()


def pct(x):
    return int(x * 100 + 0.5)          # half-up, like Excel (Python's round() is half-even)


def parse_dt(text):
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return dt.datetime.strptime(str(text)[:19], fmt)
        except ValueError:
            continue
    return None


def long_date(text):
    """'Wed, Mar 03, 2021' - the way the manual sheet shows the date an employee was added."""
    d = parse_dt(text)
    return d.strftime("%a, %b %d, %Y") if d else ""


def month_window(as_of):
    """(first day, last day with data) for a run on `as_of`: up to yesterday; the 1st reports last month."""
    through = as_of - dt.timedelta(days=1)
    return through.replace(day=1), through


def parse_recipients(raw):
    """Split a comma/semicolon/space separated list; return (valid_list, invalid_list)."""
    parts = [p.strip() for p in re.split(r"[;,\s]+", raw or "") if p.strip()]
    ok, bad, seen = [], [], set()
    for p in parts:
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", p):
            if p.lower() not in seen:
                seen.add(p.lower())
                ok.append(p)
        else:
            bad.append(p)
    return ok, bad


def parse_int_list(raw):
    out = []
    for p in re.split(r"[,\s]+", raw or ""):
        if p.strip().lstrip("-").isdigit():
            out.append(int(p))
    return out


def get_settings():
    """The single TrackerSettings row, created with the defaults the first time."""
    from ..extensions import db
    from ..models import TrackerSettings
    row = TrackerSettings.query.order_by(TrackerSettings.id).first()
    if row is None:
        row = TrackerSettings()
        db.session.add(row)
        db.session.commit()
    return row


# ── Syncing Truein data into the database ──────────────────────────────────────

def _employee_fields(e, email_of):
    mgr_id = str(e.get("manager_emp_id") or "")
    joined = parse_dt(e.get("joining_date"))
    return {
        "name": (e.get("name") or "").strip(),
        "mobile": str(e.get("mobile") or "").strip()[:30],
        "email": (e.get("email") or "").strip(),
        "manager": (e.get("manager") or "").strip(),
        "manager_emp_id": mgr_id,
        "manager_email": email_of.get(mgr_id) or "",
        "category": (e.get("category") or "").strip(),
        "staff_type": (e.get("staff_type") or "").strip(),
        "designation": (e.get("designation") or "").strip(),
        "site_point": (e.get("sub_site") or "").strip(),
        "joining_date": joined.date() if joined else None,
        "added_on": str(e.get("created_date") or "")[:40],
        "status": "active" if (e.get("status") or "").lower() == "active" else "inactive",
    }


def sync_employees(force=False, log=None):
    """Bring tracker_employees up to date from Truein. Returns the number of employees stored, or None when the
    stored copy is still fresh (so nothing was pulled). Uses the hiring app's already-pulled employee list when it
    has one, so it usually costs no Truein call at all."""
    from ..extensions import db
    from ..integrations import truein
    from ..models import TrackerEmployee
    s = get_settings()
    newest = db.session.query(db.func.max(TrackerEmployee.synced_at)).filter_by(site_name=s.site_name).scalar()
    if not force and newest and now_ist() - newest < dt.timedelta(hours=s.employee_refresh_hours):
        return None
    raw = None if force else truein.get_cached_employees_if_warm()
    if raw is None:
        if log:
            log("Pulling the employee list from Truein (about 8 calls, ~9 minutes)...")
        raw = truein._fetch_all_employees_raw()
    email_of = {str(e.get("empId")): (e.get("email") or "").strip() for e in raw}
    stamp = now_ist()
    existing = {r.emp_id: r for r in TrackerEmployee.query.filter_by(site_name=s.site_name).all()}
    seen = set()
    for e in raw:
        if e.get("site_name") != s.site_name or not e.get("empId"):
            continue
        emp_id = str(e.get("empId")).strip()
        seen.add(emp_id)
        fields = _employee_fields(e, email_of)
        row = existing.get(emp_id)
        if row is None:
            db.session.add(TrackerEmployee(emp_id=emp_id, site_name=s.site_name, synced_at=stamp, **fields))
        else:
            for k, v in fields.items():
                setattr(row, k, v)
            row.synced_at = stamp
    for emp_id, row in existing.items():        # gone from Truein's list: keep the record, mark inactive
        if emp_id not in seen and row.status != "inactive":
            row.status, row.synced_at = "inactive", stamp
    db.session.commit()
    return len(seen)


def _day_values(row):
    worked = row.get("workedHrs")
    try:
        worked = int(float(worked))
    except (TypeError, ValueError):
        worked = None
    return {
        "status": (row.get("attendanceStatus") or "").strip().upper()[:20],
        "sub_status": (row.get("subStatus") or "").strip()[:100],
        "first_in": parse_dt(row.get("firstInTime")),
        "last_out": parse_dt(row.get("lastOutTime")),
        "worked_minutes": worked,
        "approval_status": (row.get("approvalStatus") or "").strip()[:40] or None,
        "updated_by": (row.get("updatedBy") or None),
        "approved_by": (row.get("approvedBy") or None),
        "user_comment": row.get("userComment") or None,
        "admin_comment": row.get("adminComment") or None,
    }


def apply_daily_rows(site, day, rows, floor_date):
    """Store the rows Truein returned for `day`. A row is only written if it is not older than what is stored
    (source_day), and rows dated before `floor_date` (before tracking began) are ignored. Returns rows written."""
    from ..extensions import db
    from ..models import TrackerAttendanceDay as T
    latest = {}
    for row in rows:
        att = parse_dt(row.get("attendanceDate"))
        if not att or att.date() < floor_date or not row.get("emp_id"):
            continue
        latest[(str(row["emp_id"]).strip(), att.date())] = row          # a later row for the same key wins
    if not latest:
        return 0
    lo, hi = min(k[1] for k in latest), max(k[1] for k in latest)
    have = {(r.emp_id, r.att_date): (r.id, r.source_day)
            for r in db.session.query(T.id, T.emp_id, T.att_date, T.source_day)
            .filter(T.site_name == site, T.att_date >= lo, T.att_date <= hi)}
    stamp = now_ist()
    inserts, updates = [], []
    for (emp_id, att_date), row in latest.items():
        vals = _day_values(row)
        found = have.get((emp_id, att_date))
        if found is None:
            inserts.append({"site_name": site, "emp_id": emp_id, "att_date": att_date, "source_day": day,
                            "fetched_at": stamp, **vals})
        elif found[1] <= day:
            updates.append({"id": found[0], "source_day": day, "fetched_at": stamp, **vals})
    if inserts:
        db.session.bulk_insert_mappings(T, inserts)
    if updates:
        db.session.bulk_update_mappings(T, updates)
    return len(inserts) + len(updates)


def sync_days(first, through, progress=None, force=False):
    """Pull every Truein day in [first, through] that is not stored yet (oldest first, so a later change to an
    earlier date overwrites it). Each day is committed as it arrives, so an interrupted run resumes where it
    stopped. Returns the number of days pulled."""
    from ..extensions import db
    from ..integrations import truein
    from ..models import TrackerFetchDay
    site = get_settings().site_name
    have = {r.log_date: r for r in TrackerFetchDay.query.filter_by(site_name=site).all()}
    todo, d = [], first
    while d <= through:
        rec = have.get(d)
        if force or rec is None or not rec.is_final:
            todo.append(d)
        d += dt.timedelta(days=1)
    done = 0
    for d in todo:
        if progress:
            progress(f"Fetching Truein day {d.isoformat()} ({done + 1} of {len(todo)})")
        rows = truein.fetch_daily_log(d, site)
        floor = min(list(have) + [d])
        apply_daily_rows(site, d, rows, floor)
        end_of_day = dt.datetime.combine(d + dt.timedelta(days=1), dt.time())
        rec = db.session.get(TrackerFetchDay, (site, d))
        if rec is None:
            rec = TrackerFetchDay(site_name=site, log_date=d)
            db.session.add(rec)
        rec.fetched_at, rec.row_count, rec.is_final = now_ist(), len(rows), now_ist() >= end_of_day
        db.session.commit()
        have[d] = rec
        done += 1
    return done


# ── Contacts: Business Head / plant manager e-mail ─────────────────────────────

class PlantContacts:
    """Who is the Business Head of a plant. Order: admin override (Plant contacts page) -> the hiring app's
    region mapping (Business Head <-> region <-> plant) -> the sample list the trackers started with."""

    def __init__(self):
        from ..models import (BusinessHeadRegion, PlantDvtMapping, PlantNameAlias, TrackerPlantContact, User,
                              UserRole)
        from .tracker_contacts import PLANT_CONTACTS
        self.seed = {norm_key(k): v for k, v in PLANT_CONTACTS.items()}
        self.override = {c.plant_key: c for c in TrackerPlantContact.query.all()}
        bh_by_cluster = collections.defaultdict(list)
        for link, user in (BusinessHeadRegion.query.join(User, User.id == BusinessHeadRegion.business_head_id)
                           .filter(User.role == UserRole.BUSINESS_HEAD, User.is_active.is_(True))
                           .with_entities(BusinessHeadRegion, User).all()):
            bh_by_cluster[link.cluster_id].append(user.name)
        self.cluster_of = {}
        for m in PlantDvtMapping.query.filter_by(is_deleted=False).all():
            if m.cluster_id:
                for name in (m.truein_sub_site, m.plant_location_name):
                    if name:
                        self.cluster_of[norm_key(name)] = m.cluster_id
        for a in PlantNameAlias.query.all():
            if a.plant and a.plant.cluster_id:
                self.cluster_of.setdefault(norm_key(a.alias_name), a.plant.cluster_id)
        self.bh_by_cluster = {cid: sorted(set(names)) for cid, names in bh_by_cluster.items()}

    def lookup(self, plant):
        """(business head, plant manager e-mail, where the BH came from)."""
        key = norm_key(plant)
        seed_bh, seed_mgr = self.seed.get(key, (None, None))
        over = self.override.get(key)
        mgr = (over.manager_email if over and over.manager_email else seed_mgr) or ""
        if over and over.bh_name:
            return over.bh_name, mgr, "Admin"
        names = self.bh_by_cluster.get(self.cluster_of.get(key))
        if names:
            return ", ".join(names), mgr, "App regions"
        if seed_bh:
            return seed_bh, mgr, "Sample list"
        return "", mgr, "-"


# ── Data preparation (from the stored rows) ────────────────────────────────────

def load_roster(site):
    """Active employees of the site, keyed by employee id, in the shape both trackers need."""
    from ..models import TrackerEmployee
    by_id = {}
    for e in TrackerEmployee.query.filter_by(site_name=site, status="active").all():
        if (e.category or "").strip().lower() in JUNK_CATEGORIES:
            continue
        by_id[e.emp_id] = {
            "id": e.emp_id, "name": e.name or "", "mobile": e.mobile or "", "manager": e.manager or "",
            "manager_id": e.manager_emp_id or "", "manager_email": e.manager_email or "-",
            "category": e.category or "", "type": e.staff_type or "", "designation": e.designation or "",
            "joined": e.joining_date, "site_point": e.site_point or "", "added_on": long_date(e.added_on),
        }
    return by_id


def sorted_roster(roster):
    return sorted(roster.values(), key=lambda r: (r["name"].lower(), r["id"]))


def load_rows(site, first, through):
    """Stored attendance records for the window, keyed by (employee id, date)."""
    from ..models import TrackerAttendanceDay as T
    out = {}
    for r in T.query.filter(T.site_name == site, T.att_date >= first, T.att_date <= through):
        out[(r.emp_id, r.att_date)] = r
    return out


def day_code(row):
    """The code shown in the day cell (the manual sheet separates CL / COMP OFF / LWP leave from AL)."""
    status = (row.status or "").strip().upper()
    sub = (row.sub_status or "").upper()
    if status == "AL":
        if "COMP OFF" in sub:
            return "COMP OFF"
        if "LWP" in sub:
            return "LWP"
        if "LV(CL" in sub:
            return "CL"
    return status or "NA"


def build_attendance(roster, latest, first, through, contacts):
    days = [first + dt.timedelta(days=i) for i in range((through - first).days + 1)]
    unknown = collections.Counter()
    people = []
    for emp in sorted_roster(roster):
        codes = []
        for d in days:
            row = latest.get((emp["id"], d))
            codes.append(day_code(row) if row else "")
        counts = collections.Counter(c for c in codes if c)
        buckets = {"PR": 0, "AB": 0, "LWP": 0}
        for code, n in counts.items():
            bucket = STATUS_BUCKET.get(code)
            if bucket is None:
                unknown[code] += n
                bucket = "AB"
            buckets[bucket] += n
        people.append({**emp, "codes": codes, "counts": counts, **buckets})

    non_plant = {norm_key(x) for x in NON_PLANT_SITE_POINTS}
    plants = collections.OrderedDict()
    for p in people:
        if not p["site_point"] or norm_key(p["site_point"]) in non_plant:
            continue
        plants.setdefault(p["site_point"], []).append(p)
    plant_rows = []
    for plant, members in plants.items():
        pr, ab, lwp = (sum(m[k] for m in members) for k in ("PR", "AB", "LWP"))
        total = (pr + ab + lwp) or 1
        bh, mgr_email, _src = contacts.lookup(plant)
        plant_rows.append({"plant": plant, "count": len(members), "pr_days": pr, "ab_days": ab, "lwp_days": lwp,
                           "work_days": len(days), "total_days": pr + ab + lwp,
                           "pr": pr / total, "ab": ab / total, "lwp": lwp / total, "bh": bh, "mgr_email": mgr_email})
    plant_rows.sort(key=lambda r: (r["pr"], r["plant"].lower()))
    return {"days": days, "people": people, "plants": plant_rows, "unknown": unknown}


def is_regularization(row):
    """A day whose punches were regularised (Truein sub-status REG) and not left pending / rejected.

    The daily log has no approver, so PND (pending) and RJT (rejected) days are the only ones that are not
    final regularisations. approvalStatus is not used: it is "-" on virtually every row."""
    if "REG" not in (row.sub_status or "").upper().replace(" ", "").split(","):
        return False
    return (row.status or "").upper() not in ("PND", "RJT")


def build_regularization(roster, latest, contacts):
    items = []
    for (emp_id, att_date), row in sorted(latest.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        emp = roster.get(emp_id)
        if not emp or not is_regularization(row):
            continue
        items.append({"emp": emp, "date": att_date, "row": row})
    per_emp = collections.OrderedDict()
    for it in items:
        per_emp.setdefault(it["emp"]["id"], []).append(it)
    summary = []
    for emp_id, its in per_emp.items():
        e = its[0]["emp"]
        bh, _mgr, _src = contacts.lookup(e["site_point"])
        summary.append({"id": emp_id, "name": e["name"], "designation": e["designation"], "site_point": e["site_point"],
                        "count": len(its), "manager_id": e["manager_id"], "manager": e["manager"],
                        "manager_email": e["manager_email"], "bh": bh})
    summary.sort(key=lambda r: (-r["count"], r["name"].lower()))
    return {"items": items, "summary": summary}


def regularization_status(row):
    return {"approved": "Approved", "pending": "Pending", "rejected": "Rejected"}.get(
        (row.approval_status or "").strip().lower(), "Approved")


def minutes_to_day_fraction(value):
    try:
        return float(value) / 1440.0
    except (TypeError, ValueError):
        return None


# ── Excel ──────────────────────────────────────────────────────────────────────

def _fill(hex_colour):
    return PatternFill("solid", start_color=hex_colour, end_color=hex_colour)


def _style_header(ws, row, first_col, last_col, colour, font_size=11, wrap=True):
    for c in range(first_col, last_col + 1):
        cell = ws.cell(row, c)
        cell.font = Font(name="Calibri", size=font_size, bold=True)
        cell.fill = _fill(colour)
        cell.alignment = CENTER_WRAP if wrap else CENTER
        cell.border = BORDER


def _set_widths(ws, widths):
    for col, w in widths.items():
        ws.column_dimensions[col].width = w


def _id_value(emp_id):
    return int(emp_id) if str(emp_id).isdigit() else emp_id


def attendance_workbook(data, path, site):
    wb = Workbook()
    ws = wb.active
    ws.title = "Main"
    days = data["days"]
    code_order = ["PR", "AB", "FO", "WO", "CL", "POW", "POH", "NA", "COMP OFF", "AL", "LWP", "PH"]
    head = ["Base Site Name", "Site Point", "Employee-Id", "Name", "Mobile", "Manager", "Staff Category",
            "Employee Type", "Designation", "Joining Date(DD-MM-YYYY)", "Site Point", "Last Working Day",
            "Staff Status", "Description"]
    head += [f"{d:%d-%b} ({d:%a})" for d in days] + ["added on "]
    n_fixed, n_days = len(head) - len(days) - 1, len(days)
    code_cols = code_order + ["Sum", "PR 1", "Ab 1", "LWP 1"]
    ws.append(head + code_cols)
    _style_header(ws, 1, 1, n_fixed + n_days + 1, "E5E0EC", font_size=8, wrap=False)
    _style_header(ws, 1, n_fixed + n_days + 2, n_fixed + n_days + 1 + len(code_cols), "DBEEF4", font_size=10)
    ws.row_dimensions[1].height = 26.25
    for p in data["people"]:
        counts = p["counts"]
        row = [site, p["site_point"], _id_value(p["id"]), p["name"], p["mobile"], p["manager"], p["category"],
               p["type"], p["designation"], p["joined"], p["site_point"], "-", "Active", "Status(Old)"] \
            + p["codes"] + [p["added_on"]]
        row += [counts.get(c, 0) for c in code_order] + [sum(counts.values()), p["PR"], p["AB"], p["LWP"]]
        ws.append(row)
        ws.cell(ws.max_row, 10).number_format = "dd-mm-yyyy"
        for c in range(1, n_fixed + n_days + 2):
            ws.cell(ws.max_row, c).font = Font(name="Cambria", size=8)
        for c in range(n_fixed + n_days + 2, n_fixed + n_days + 2 + len(code_cols)):
            cell = ws.cell(ws.max_row, c)
            cell.font = Font(name="Calibri", size=10)
            cell.alignment = CENTER
            cell.border = BORDER
    ws.auto_filter.ref = f"A1:{get_column_letter(ws.max_column)}{max(ws.max_row, 2)}"
    ws.column_dimensions["B"].width = 22.7
    ws.column_dimensions[get_column_letter(n_fixed + n_days + 1)].width = 17.6

    tr = wb.create_sheet("Tracker")
    tr.append(["Plant Name", "Count of Employees", "Total Present Days", "Total Absent Days", "Total LWP",
               "Working Days (until when the Tracker is made)", "Total Working Days", "PR % ", "AB % ", "LWP % ",
               "PR %  + LWP%", "AB % ", "BH", "Manager Id"])
    _style_header(tr, 1, 1, 14, "E6B9B8", font_size=12)
    tr.row_dimensions[1].height = 42.75
    for r in data["plants"]:
        tr.append([r["plant"], r["count"], r["pr_days"], r["ab_days"], r["lwp_days"], r["work_days"],
                   r["total_days"], r["pr"], r["ab"], r["lwp"], r["pr"] + r["lwp"], r["ab"], r["bh"], r["mgr_email"]])
        colour = "FFFF0000" if r["pr"] <= PR_RED_UP_TO else ("FFFFFF00" if r["pr"] <= PR_YELLOW_UP_TO else "FF00B050")
        for c in range(1, 15):
            cell = tr.cell(tr.max_row, c)
            cell.font = Font(name="Calibri", size=11)
            cell.alignment = CENTER
            cell.border = BORDER
            if c <= 11:
                cell.fill = _fill(colour)
            if 8 <= c <= 12:
                cell.number_format = "0%"
    _set_widths(tr, {"A": 29.1, "B": 13.4, "C": 14.6, "D": 16.1, "E": 11.7, "F": 9.1, "G": 9.1, "H": 9.1,
                     "I": 9.1, "J": 9.1, "K": 9.1, "L": 9.1, "M": 17.3, "N": 40})
    wb.save(path)


def regularization_workbook(data, path, site, min_for_mail):
    wb = Workbook()
    tr = wb.active
    tr.title = "Tracker"
    tr.append(["Employee Code", "Name", "Designation", "Site Point", "No of Regularisation ", "Manager Employee-Id",
               "Manager", "Manager Email", "BH"])
    _style_header(tr, 1, 1, 9, "E5E0EC", wrap=False)
    for r in data["summary"]:
        tr.append([_id_value(r["id"]), r["name"], r["designation"], r["site_point"], r["count"], r["manager_id"],
                   r["manager"], r["manager_email"], r["bh"]])
        red = r["count"] >= min_for_mail
        for c in range(1, 10):
            cell = tr.cell(tr.max_row, c)
            cell.font = Font(name="Calibri", size=11, color="FFFF0000" if red else None)
            cell.alignment = CENTER
            cell.border = BORDER
    _set_widths(tr, {"A": 15, "B": 36.9, "C": 33.6, "D": 29.1, "E": 19.7, "F": 20.9, "G": 27.9, "H": 38.6, "I": 19.6})

    ws = wb.create_sheet("Main")
    ws.append(["Sr_No", "Base Site Name", "Employee-Id", "Name", "Mobile", "Manager", "Manager Employee-Id",
               "Manager Email", "Employee Type", "Designation", "Site Point", "Attendance Date", "In-Time",
               "Out-Time", "Worked Hrs", "Updated By", "Approved By", "Admin Comment", "User Comment", "Status",
               "Category ", "DOJ", "Added On "])
    for c in range(1, 24):
        ws.cell(1, c).border = BORDER
    for n, it in enumerate(data["items"], start=1):
        e, row = it["emp"], it["row"]
        ws.append([n, site, _id_value(e["id"]), e["name"], e["mobile"], e["manager"], e["manager_id"],
                   e["manager_email"], e["type"], e["designation"], e["site_point"],
                   dt.datetime.combine(it["date"], dt.time()), row.first_in, row.last_out,
                   minutes_to_day_fraction(row.worked_minutes), row.updated_by or e["name"],
                   row.approved_by or e["manager"], row.admin_comment or None, row.user_comment or None,
                   regularization_status(row), e["category"], e["joined"], e["added_on"]])
        r = ws.max_row
        for c in range(1, 24):
            ws.cell(r, c).border = BORDER
        ws.cell(r, 12).number_format = "dd-mm-yyyy"
        ws.cell(r, 13).number_format = "dd-mm-yyyy hh:mm"
        ws.cell(r, 14).number_format = "dd-mm-yyyy hh:mm"
        ws.cell(r, 15).number_format = "[h]:mm"
        ws.cell(r, 22).number_format = "dd-mm-yyyy"
    ws.auto_filter.ref = f"A1:W{max(ws.max_row, 2)}"
    _set_widths(ws, {"A": 8.6, "B": 17.1, "C": 14.6, "D": 36.9, "E": 11.0, "F": 27.9, "G": 23.0, "H": 38.6, "I": 17.0,
                     "J": 33.6, "K": 29.1, "L": 18.3, "M": 20, "N": 20, "O": 13.6, "P": 37.3, "Q": 27.9, "R": 23.9,
                     "S": 70.6, "T": 11, "U": 21.0, "V": 12, "W": 20})
    wb.save(path)


# ── Mail ───────────────────────────────────────────────────────────────────────

def attendance_mail_table(data):
    head = ["Plant Name", "Count of Employees", "PR %", "AB %", "LWP %", "BH"]
    rows = [[r["plant"], r["count"], f"{pct(r['pr'])}%", f"{pct(r['ab'])}%", f"{pct(r['lwp'])}%", r["bh"]]
            for r in data["plants"]]
    return head, rows


def regularization_mail_table(data, min_for_mail):
    head = ["Employee Code", "Name", "Designation", "Site Point", "No of Regularisation", "Manager", "BH"]
    rows = [[r["id"], r["name"], r["designation"], r["site_point"], r["count"], r["manager"], r["bh"]]
            for r in data["summary"] if r["count"] >= min_for_mail]
    return head, rows


def html_table(head, rows, lean=False):
    """The mail table, all text black. Font and colour sit on the table (cells inherit them) so a long list stays
    small - Gmail clips a mail's HTML beyond ~100 KB. `lean` also drops the optional </td></tr> end tags (valid HTML)."""
    end_td, end_tr = ("", "") if lean else ("</td>", "</tr>")
    out = ['<table border="1" cellspacing="0" cellpadding="3" '
           'style="border-collapse:collapse;border:1px solid #000;color:#000;font:11pt Calibri,Arial,sans-serif">']
    out.append('<tr align="center">' + "".join(
        f'<th style="padding:8px 14px">{html.escape(str(h))}</th>' for h in head) + "</tr>")
    for r in rows:
        out.append('<tr align="center">' + "".join(f"<td>{html.escape(str(v))}{end_td}" for v in r) + end_tr)
    out.append("</table>")
    return "".join(out)


def text_table(head, rows):
    cols = list(zip(*([head] + [[str(v) for v in r] for r in rows])))
    widths = [max(len(str(v)) for v in col) for col in cols]
    line = lambda r: "  ".join(str(v).ljust(w) for v, w in zip(r, widths))      # noqa: E731
    return "\n".join([line(head), line(["-" * w for w in widths])] + [line(r) for r in rows])


def build_message(settings, sender_address, subject, intro, head, rows, to, cc, attachment_path, attachment_name):
    sig_html = "<br>".join(f"<b>{html.escape(line)}</b>" for line in (settings.signature or "").splitlines() if line.strip())

    def page(lean):
        return f"""<div style="font-family:Calibri,Arial,sans-serif;font-size:11pt;color:#000;">
<p>{html.escape(SALUTATION)}</p>
<p>{html.escape(intro)}</p>
{html_table(head, rows, lean)}
<p>&nbsp;</p>
<p>Regards</p>
<p>{sig_html}</p>
</div>"""
    body_html = page(False)
    if len(body_html.encode("utf-8")) > LEAN_BODY_BYTES:
        body_html = page(True)
    # The plain-text twin only matters to clients that cannot show HTML; a huge one is not worth sending twice.
    body_text = (f"{SALUTATION}\n\n{intro}\n\n"
                 + (text_table(head, rows) if len(rows) <= 150 else "(The full list is in the attached Excel.)")
                 + f"\n\nRegards\n{settings.signature or ''}\n")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((settings.from_name or "", sender_address))
    msg["To"] = ", ".join(to)
    if cc:
        msg["Cc"] = ", ".join(cc)
    msg["Message-ID"] = make_msgid(domain=(sender_address.split("@")[-1] or "rdc.in"))
    msg.set_content(body_text)
    msg.add_alternative(body_html, subtype="html")
    with open(attachment_path, "rb") as f:
        msg.add_attachment(f.read(), maintype="application",
                           subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename=attachment_name)
    return msg, body_html


def smtp_settings():
    """(smtp config, sender address) from Admin -> Email Settings; raises RuntimeError when mail is not set up."""
    from ..utils import get_db_mail_config
    cfg = get_db_mail_config()
    if not cfg["username"]:
        raise RuntimeError("E-mail is not set up (Admin -> Email Settings).")
    address = parseaddr(cfg["sender"] or "")[1] or cfg["username"]
    return cfg, address


def send_message(cfg, msg, recipients):
    with smtplib.SMTP(cfg["server"], cfg["port"], timeout=60) as s:
        s.ehlo()
        s.starttls()
        s.ehlo()
        s.login(cfg["username"], cfg["password"])
        s.send_message(msg, to_addrs=recipients)


# ── Running a tracker ──────────────────────────────────────────────────────────

@contextmanager
def _exclusive(app):
    """Only one tracker run / data refresh at a time (Truein allows one call a minute for the whole key)."""
    from ..extensions import db
    if not _run_lock.acquire(blocking=False):
        yield False
        return
    conn = None
    try:
        with app.app_context():
            if db.engine.dialect.name == "mysql":
                conn = db.engine.connect()
                if not conn.exec_driver_sql("SELECT GET_LOCK(%s, 0)", (_LOCK_NAME,)).scalar():
                    yield False
                    return
        yield True
    finally:
        if conn is not None:
            try:
                conn.exec_driver_sql("SELECT RELEASE_LOCK(%s)", (_LOCK_NAME,))
            finally:
                conn.close()
        _run_lock.release()


def is_running():
    from ..models import TrackerRun
    fresh = now_ist() - dt.timedelta(hours=6)
    return TrackerRun.query.filter(TrackerRun.status == "running", TrackerRun.started_at >= fresh).first() is not None


def _new_run(tracker, triggered_by, user_id, as_of, schedule=None):
    from ..extensions import db
    from ..models import TrackerRun
    run = TrackerRun(tracker=tracker, triggered_by=triggered_by, triggered_by_user=user_id, status="running",
                     started_at=now_ist(), as_of=as_of, schedule_id=schedule.id if schedule else None,
                     schedule_name=schedule.name if schedule else None)
    db.session.add(run)
    db.session.commit()
    return run


def _progress(run_id):
    from ..extensions import db
    from ..models import TrackerRun

    def say(text):
        r = db.session.get(TrackerRun, run_id)
        if r is not None:
            r.progress = text[:300]
            db.session.commit()
    return say


def _finish(run_id, status, message=None):
    from ..extensions import db
    from ..models import TrackerRun
    db.session.rollback()
    run = db.session.get(TrackerRun, run_id)
    run.status, run.finished_at, run.progress = status, now_ist(), None
    if message is not None:
        run.message = message[:3000]
    db.session.commit()


def run_data_sync(app, triggered_by="schedule", user_id=None, force_employees=False):
    """Bring the stored employees + attendance up to date. Returns the run id, or None if something else is running."""
    from ..extensions import db
    with _exclusive(app) as got:
        if not got:
            return None
        with app.app_context():
            as_of = now_ist().date()
            first, through = month_window(as_of)
            run = _new_run(DATA_SYNC, triggered_by, user_id, as_of)
            run.period_from, run.period_to = first, through
            db.session.commit()
            run_id, say = run.id, _progress(run.id)
            try:
                say("Updating the employee list")
                n = sync_employees(force=force_employees, log=say)
                fetched = sync_days(first, through, say)
                run = db.session.get(type(run), run_id)
                run.days_fetched = fetched
                run.employees_count = n
                db.session.commit()
                _finish(run_id, "success", f"{fetched} new day(s) fetched for {first:%d/%m/%Y} to {through:%d/%m/%Y}; "
                        + ("employee list refreshed." if n is not None else "employee list was still fresh."))
            except Exception as exc:        # recorded, never raised
                app.logger.error(f"[Trackers] data refresh failed: {exc}")
                _finish(run_id, "failed", f"{type(exc).__name__}: {exc}")
            return run_id


def run_tracker(app, tracker, *, schedule_id=None, triggered_by="manual", user_id=None, to=None, cc=None,
                send=True, as_of=None, period_label=None):
    """Build one tracker and (optionally) e-mail it. `to`/`cc` (lists) override the schedule's recipients.
    `period_label` (e.g. "October 2026") words the subject, intro and file name as a whole month instead of
    "as of <day>"; the days reported still come from `as_of`.
    Returns the TrackerRun id, or None if another run is in progress. Never raises: problems are recorded
    on the run so they show in the log."""
    from ..extensions import db
    from ..models import TrackerRun, TrackerSchedule
    with _exclusive(app) as got:
        if not got:
            return None
        with app.app_context():
            schedule = db.session.get(TrackerSchedule, schedule_id) if schedule_id else None
            as_of = as_of or now_ist().date()
            first, through = month_window(as_of)
            run = _new_run(tracker, triggered_by, user_id, as_of, schedule)
            run.period_from, run.period_to = first, through
            db.session.commit()
            run_id, say = run.id, _progress(run.id)
            try:
                settings = get_settings()
                site = settings.site_name
                min_regs = (schedule.min_regularizations if schedule else None) or DEFAULT_MIN_REGULARIZATIONS
                max_rows = (schedule.mail_max_rows if schedule else None) or DEFAULT_MAIL_MAX_ROWS
                if to is None:
                    to = parse_recipients(schedule.to_list if schedule else "")[0]
                    cc = parse_recipients(schedule.cc_list if schedule else "")[0]
                cc = cc or []

                say("Updating the employee list")
                sync_employees(log=say)
                fetched = sync_days(first, through, say)
                say("Building the tracker")
                roster = load_roster(site)
                if not roster:
                    raise RuntimeError("No active employees are stored yet - run 'Refresh data' on the Trackers page.")
                latest = load_rows(site, first, through)
                if not latest:
                    raise RuntimeError(f"No attendance is stored for {first:%d/%m/%Y} to {through:%d/%m/%Y}.")
                contacts = PlantContacts()

                out_dir = os.path.join(files_dir(), f"{as_of:%Y-%m}")
                os.makedirs(out_dir, exist_ok=True)
                stamp = now_ist().strftime("%Y%m%d-%H%M%S")
                notes = []
                if tracker == ATTENDANCE:
                    data = build_attendance(roster, latest, first, through, contacts)
                    if data["unknown"]:
                        notes.append("Statuses counted as absent: "
                                     + ", ".join(f"{k} {v}" for k, v in sorted(data["unknown"].items())))
                    missing = sorted({r["plant"] for r in data["plants"] if not r["bh"]})
                    if missing:
                        notes.append(f"No Business Head for {len(missing)} plant(s): " + ", ".join(missing[:15])
                                     + (" ..." if len(missing) > 15 else ""))
                    name = (f"Attendance tracker - {period_label}.xlsx" if period_label
                            else f"Attendance tracker - {ordinal(as_of.day)} {as_of:%B}'{as_of:%y}.xlsx")
                    path = os.path.join(out_dir, f"{stamp} {name}")
                    attendance_workbook(data, path, site)
                    head, rows = attendance_mail_table(data)
                    total_rows = len(rows)
                    when = f"{ordinal(as_of.day)} {as_of:%B %y}"
                    subject = (f"{TRACKER_LABEL} Attendance Tracker for {period_label}" if period_label
                               else f"{TRACKER_LABEL} Attendance Tracker as of {when}")
                    intro = (ATTENDANCE_INTRO.replace("as of {date}", "for {date}").format(date=period_label)
                             if period_label else ATTENDANCE_INTRO.format(date=when))
                else:
                    data = build_regularization(roster, latest, contacts)
                    name = (f"Regularisation Tracker for {period_label}.xlsx" if period_label
                            else f"Regularisation Tracker as of {ordinal(as_of.day)} {as_of:%B %Y}.xlsx")
                    path = os.path.join(out_dir, f"{stamp} {name}")
                    regularization_workbook(data, path, site, min_regs)
                    head, rows = regularization_mail_table(data, min_regs)
                    total_rows = len(rows)
                    when = f"{ordinal(as_of.day)} {as_of:%B}'{as_of:%y}"
                    subject = (f"{TRACKER_LABEL} Regularization Tracker for {period_label}" if period_label
                               else f"{TRACKER_LABEL} Regularization Tracker as on {when}")
                    intro = (REGULARIZATION_INTRO.replace("as on {date}", "for {date}").format(date=period_label)
                             if period_label else REGULARIZATION_INTRO.format(date=when))
                    if max_rows and total_rows > max_rows:
                        rows = rows[:max_rows]
                        intro += (f" Showing the top {len(rows)} of {total_rows} employees with {min_regs}+ "
                                  "regularisations; the full list is in the attached Excel.")
                    notes.append(f"{len(data['items'])} regularisations by {len(data['summary'])} people, "
                                 f"{total_rows} with {min_regs}+.")

                cfg, address = smtp_settings() if send else (None, None)
                msg, body_html = build_message(settings, address or "no-reply@rdc.in", subject, intro, head, rows, to, cc,
                                               path, name)
                preview = os.path.splitext(path)[0] + ".html"
                with open(preview, "w", encoding="utf-8") as f:
                    f.write(body_html)
                body_size = len(body_html.encode("utf-8"))
                notes.append(f"Mail body {body_size / 1024:.0f} KB, {len(rows)} row(s).")
                if body_size > GMAIL_CLIP_BYTES:
                    notes.append("WARNING: Gmail cuts mails over ~100 KB off at the end - the last rows may only show "
                                 "under 'View entire message'. The attached Excel has everybody.")

                run = db.session.get(TrackerRun, run_id)
                run.subject, run.attachment_name = subject[:300], name
                run.file_path, run.preview_path, run.file_size = path, preview, os.path.getsize(path)
                run.to_list, run.cc_list = ", ".join(to), ", ".join(cc)
                run.employees_count, run.rows_in_mail, run.total_rows, run.days_fetched = len(roster), len(rows), total_rows, fetched
                run.mail_status = "not_sent"
                db.session.commit()

                if send:
                    if not to:
                        raise RuntimeError("No valid recipient in To - nothing was sent.")
                    say("Sending the e-mail")
                    try:
                        send_message(cfg, msg, to + cc)
                    except Exception as exc:
                        run = db.session.get(TrackerRun, run_id)
                        run.mail_status = "failed"
                        db.session.commit()
                        raise RuntimeError(f"The e-mail could not be sent: {exc}")
                    run = db.session.get(TrackerRun, run_id)
                    run.mail_status = "sent"
                    db.session.commit()
                    notes.insert(0, "Sent to " + ", ".join(to) + (f" (cc {', '.join(cc)})" if cc else "") + ".")
                else:
                    notes.insert(0, "Built only - nothing was e-mailed.")
                _finish(run_id, "success", "\n".join(notes))
            except Exception as exc:        # recorded, never raised: a failed run must be visible, never fatal
                app.logger.error(f"[Trackers] {tracker} run failed: {exc}")
                _finish(run_id, "failed", f"{type(exc).__name__}: {exc}")
            try:
                apply_retention()
            except Exception as exc:   # pragma: no cover - cleanup must never fail a run
                app.logger.error(f"[Trackers] file cleanup failed: {exc}")
            return run_id


def start_in_background(target, *args, **kwargs):
    """Run a tracker / data refresh on its own thread (a cold run takes ~35 minutes)."""
    threading.Thread(target=target, args=args, kwargs=kwargs, daemon=True, name="tracker-run").start()


def apply_retention():
    """Delete tracker files older than the configured number of days (0 = keep everything)."""
    from ..extensions import db
    from ..models import TrackerRun
    days = int(get_settings().file_keep_days or 0)
    if days <= 0:
        return 0
    cutoff = now_ist() - dt.timedelta(days=days)
    root = os.path.abspath(files_dir())
    removed = 0
    for run in TrackerRun.query.filter(TrackerRun.is_deleted.is_(False), TrackerRun.file_path.isnot(None),
                                       TrackerRun.started_at < cutoff).all():
        for p in (run.file_path, run.preview_path):
            if p and os.path.abspath(p).startswith(root + os.sep) and os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        run.is_deleted = True
        removed += 1
    if removed:
        db.session.commit()
    return removed


# ── Schedules ──────────────────────────────────────────────────────────────────

def weekdays_of(s):
    return sorted({n for n in parse_int_list(s.weekdays) if 0 <= n <= 6})


def month_days_of(s):
    """Dates of the month, 1-31, with 0 (= the last day) at the end."""
    return sorted({n for n in parse_int_list(s.month_days) if 0 <= n <= 31}, key=lambda n: (n == 0, n))


def _week_start(d):
    return d - dt.timedelta(days=d.weekday())


def schedule_matches_date(s, d):
    """Does this schedule send on calendar day `d` (ignoring the time of day)?"""
    if s.active_from and d < s.active_from:
        return False
    if s.active_until and d > s.active_until:
        return False
    f = s.frequency
    if f in ("DAILY", "WEEKLY"):
        return d.weekday() in (weekdays_of(s) or ([] if f == "WEEKLY" else list(range(7))))
    if f == "BIWEEKLY":
        anchor = s.anchor_date or (s.created_at.date() if s.created_at else d)
        weeks = (_week_start(d) - _week_start(anchor)).days // 7
        return d.weekday() in weekdays_of(s) and weeks >= 0 and weeks % 2 == 0
    if f == "MONTHLY":
        last = calendar.monthrange(d.year, d.month)[1]
        wanted = {last if n == 0 else min(n, last) for n in month_days_of(s)}
        return d.day in wanted
    return False


def describe_schedule(s):
    """A plain-words summary, e.g. 'Every Monday and Thursday at 09:00'."""
    t = f"{s.hour:02d}:{s.minute:02d}"
    days = [WEEKDAY_NAMES[n] for n in weekdays_of(s)]

    def join(items):
        return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]
    if s.frequency == "DAILY":
        if len(days) in (0, 7):
            return f"Every day at {t}"
        return f"Every {join(days)} at {t}"
    if s.frequency == "WEEKLY":
        return f"Every {join(days)} at {t}" if days else "Weekly (no day chosen)"
    if s.frequency == "BIWEEKLY":
        return (f"Every 2 weeks on {join(days)} at {t}" if days else "Every 2 weeks (no day chosen)") + \
            (f", starting the week of {s.anchor_date:%d/%m/%Y}" if s.anchor_date else "")
    if s.frequency == "MONTHLY":
        nums = [("the last day" if n == 0 else ordinal(n)) for n in month_days_of(s)]
        return f"Monthly on {join(nums)} at {t}" if nums else "Monthly (no date chosen)"
    return "-"


def next_run(s, now=None):
    """The next moment this schedule is due (IST), or None if it is off / has no recipients / never matches."""
    if not s.enabled or not parse_recipients(s.to_list)[0]:
        return None
    now = now or now_ist()
    day = now.date()
    for _ in range(800):
        if schedule_matches_date(s, day):
            slot = dt.datetime.combine(day, dt.time(s.hour, s.minute))
            if slot > now:
                return slot
        day += dt.timedelta(days=1)
    return None


def _slot_due(now, slot, runs):
    """Shared catch-up rule: once today's slot has passed and no scheduled run has started since it (success or
    still running) - which also catches up after the server was off at the slot. A failed run is retried after
    30 minutes, at most 3 times a day."""
    if now < slot:
        return False
    since = sorted((r for r in runs if r.started_at >= slot), key=lambda r: r.started_at, reverse=True)
    if any(r.status in ("success", "running") for r in since):
        return False
    if since:
        if len(since) >= _MAX_FAILED_PER_DAY:
            return False
        if now - since[0].started_at < _RETRY_AFTER:
            return False
    return True


def due_now(s, now=None):
    from ..models import TrackerRun
    if not s.enabled or not parse_recipients(s.to_list)[0]:
        return False
    now = now or now_ist()
    if not schedule_matches_date(s, now.date()):
        return False
    slot = now.replace(hour=s.hour, minute=s.minute, second=0, microsecond=0)
    runs = TrackerRun.query.filter(TrackerRun.schedule_id == s.id, TrackerRun.triggered_by == "schedule",
                                   TrackerRun.started_at >= slot).all()
    return _slot_due(now, slot, runs)


def sync_due(settings, now=None):
    from ..models import TrackerRun
    if not settings.sync_enabled:
        return False
    now = now or now_ist()
    slot = now.replace(hour=settings.sync_hour, minute=settings.sync_minute, second=0, microsecond=0)
    runs = TrackerRun.query.filter(TrackerRun.tracker == DATA_SYNC, TrackerRun.triggered_by == "schedule",
                                   TrackerRun.started_at >= slot).all()
    return _slot_due(now, slot, runs)


def next_sync(settings, now=None):
    if not settings.sync_enabled:
        return None
    now = now or now_ist()
    slot = now.replace(hour=settings.sync_hour, minute=settings.sync_minute, second=0, microsecond=0)
    return slot if slot > now else slot + dt.timedelta(days=1)


# ── Scheduler thread ───────────────────────────────────────────────────────────

def _fail_interrupted(app):
    """Runs left 'running' by a restart/crash are marked failed (nothing is still working on them)."""
    from ..extensions import db
    from ..models import TrackerRun
    with app.app_context():
        if db.engine.dialect.name == "mysql":
            with db.engine.connect() as c:
                if c.exec_driver_sql("SELECT IS_USED_LOCK(%s)", (_LOCK_NAME,)).scalar() is not None:
                    return
        n = 0
        for run in TrackerRun.query.filter_by(status="running").all():
            run.status, run.message, run.finished_at, run.progress = (
                "failed", "Interrupted (the server stopped during the run). Data already fetched is kept.", now_ist(), None)
            n += 1
        if n:
            db.session.commit()


def _scheduler_loop(app):
    from ..extensions import db
    from ..models import TrackerSchedule
    time.sleep(25)   # let the app finish starting before the first check
    try:
        _fail_interrupted(app)
    except Exception as exc:
        app.logger.error(f"[Trackers] startup cleanup failed: {exc}")
    while True:
        try:
            with app.app_context():
                settings = get_settings()
                if sync_due(settings):
                    run_data_sync(app, "schedule")
                for s in TrackerSchedule.query.filter_by(enabled=True).order_by(TrackerSchedule.id).all():
                    if due_now(s):
                        run_tracker(app, s.tracker, schedule_id=s.id, triggered_by="schedule")
        except Exception as exc:
            app.logger.error(f"[Trackers] scheduler tick failed: {exc}")
        finally:
            try:
                db.session.remove()
            except Exception:
                pass
        time.sleep(_POLL_S)


def start_tracker_scheduler(app):
    """Start the scheduler thread once per process (skipped in tests / non-MySQL). Returns True if started."""
    global _started
    from ..extensions import db
    if app.config.get("TESTING") or "pytest" in sys.modules:
        return False
    with app.app_context():
        if db.engine.dialect.name != "mysql":
            return False
    with _lock:
        if _started:
            return False
        _started = True
    threading.Thread(target=_scheduler_loop, args=(app,), daemon=True, name="tracker-scheduler").start()
    return True
