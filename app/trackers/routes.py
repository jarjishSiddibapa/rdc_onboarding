"""
Trackers screens (2026-10-29): Attendance + Regularization trackers - send now, automatic schedules, logs, the
stored Truein data, settings and plant contacts. Everything here is limited to Super Admin, Head HR and HR Manager.
The work itself lives in app/services/trackers.py.
"""
import datetime as dt
import os
from functools import wraps
from urllib.parse import urlencode

from flask import (abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for)
from flask_login import current_user, login_required

from ..extensions import db, limiter
from ..models import (TrackerAttendanceDay, TrackerEmployee, TrackerFetchDay, TrackerPlantContact, TrackerRun,
                      TrackerSchedule, UserRole)
from ..services import trackers as svc
from ..timeutil import now_ist
from ..utils import log_audit, role_required
from . import trackers_bp

ALLOWED_ROLES = (UserRole.SUPER_ADMIN, UserRole.HEAD_HR, UserRole.HR_MANAGER)
_PP_CHOICES = (10, 25, 50, 100)


def tracker_access(f):
    """Logged in AND Super Admin / Head HR / HR Manager - nobody else can open any Trackers page."""
    @wraps(f)
    @login_required
    @role_required(*ALLOWED_ROLES)
    def wrapper(*args, **kwargs):
        return f(*args, **kwargs)
    return wrapper


def _per_page(default):
    v = request.args.get("per_page", default, type=int)
    return v if v in _PP_CHOICES else default


def _pg_base():
    args = {k: v for k, v in request.args.items() if k not in ("page", "per_page") and v}
    return request.path + ("?" + urlencode(args) + "&" if args else "?")


def _date_arg(name):
    try:
        return dt.date.fromisoformat((request.args.get(name) or "").strip())
    except ValueError:
        return None


def _form_date(name):
    try:
        return dt.date.fromisoformat((request.form.get(name) or "").strip())
    except ValueError:
        return None


def _busy():
    return svc.is_running() or svc._run_lock.locked()


# ── Overview ───────────────────────────────────────────────────────────────────

def _data_status(site):
    first, last, n_days, n_final = db.session.query(
        db.func.min(TrackerFetchDay.log_date), db.func.max(TrackerFetchDay.log_date), db.func.count(),
        db.func.sum(db.case((TrackerFetchDay.is_final.is_(True), 1), else_=0))
    ).filter(TrackerFetchDay.site_name == site).one()
    emp_active = TrackerEmployee.query.filter_by(site_name=site, status="active").count()
    emp_synced = db.session.query(db.func.max(TrackerEmployee.synced_at)).filter_by(site_name=site).scalar()
    att_rows = TrackerAttendanceDay.query.filter_by(site_name=site).count()
    return {"first": first, "last": last, "days": n_days or 0, "final": int(n_final or 0), "employees": emp_active,
            "emp_synced": emp_synced, "att_rows": att_rows}


@trackers_bp.route("/")
@tracker_access
def index():
    settings = svc.get_settings()
    schedules = TrackerSchedule.query.order_by(TrackerSchedule.tracker, TrackerSchedule.name).all()
    last_run = {}
    for r in TrackerRun.query.filter(TrackerRun.schedule_id.isnot(None)).order_by(TrackerRun.started_at.desc()).limit(300):
        last_run.setdefault(r.schedule_id, r)
    rows = [{"s": s, "when": svc.describe_schedule(s), "next": svc.next_run(s), "last": last_run.get(s.id),
             "to": svc.parse_recipients(s.to_list)[0], "cc": svc.parse_recipients(s.cc_list)[0]} for s in schedules]
    # suggested recipients for the "Send now" box: the first schedule of each tracker
    defaults = {}
    for s in schedules:
        defaults.setdefault(s.tracker, {"to": s.to_list or "", "cc": s.cc_list or ""})
    runs = TrackerRun.query.order_by(TrackerRun.started_at.desc()).limit(8).all()
    return render_template("trackers/index.html", settings=settings, rows=rows, runs=runs, defaults=defaults,
                           data=_data_status(settings.site_name), next_sync=svc.next_sync(settings),
                           running=_busy(), labels=svc.TRACKER_LABELS, my_email=current_user.email)


@trackers_bp.route("/status")
@tracker_access
def status():
    run = TrackerRun.query.filter(TrackerRun.status == "running").order_by(TrackerRun.started_at.desc()).first()
    last = TrackerRun.query.order_by(TrackerRun.started_at.desc()).first()
    return jsonify({"running": _busy(), "progress": run.progress if run else None,
                    "last_id": last.id if last else None, "last_status": last.status if last else None})


# ── Send now / refresh data ────────────────────────────────────────────────────

def _start(target, *args, **kwargs):
    app = current_app._get_current_object()
    svc.start_in_background(target, app, *args, **kwargs)


@trackers_bp.route("/send", methods=["POST"])
@tracker_access
@limiter.limit("20 per hour")
def send_now():
    tracker = request.form.get("tracker", "")
    action = request.form.get("action", "send")          # send | test | build
    if tracker not in (svc.ATTENDANCE, svc.REGULARIZATION):
        flash("Choose which tracker to send.", "danger")
        return redirect(url_for("trackers.index"))
    if _busy():
        flash("A tracker run or data refresh is already in progress. Wait for it to finish (see Logs).", "warning")
        return redirect(url_for("trackers.logs"))
    to, bad_to = svc.parse_recipients(request.form.get("to", ""))
    cc, bad_cc = svc.parse_recipients(request.form.get("cc", ""))
    if action == "test":
        to, cc = [current_user.email], []
    elif action == "send":
        if bad_to or bad_cc:
            flash("These e-mail addresses look wrong: " + ", ".join((bad_to + bad_cc)[:5]), "danger")
            return redirect(url_for("trackers.index"))
        if not to:
            flash("Enter at least one address in To, or use 'Send test to me'.", "danger")
            return redirect(url_for("trackers.index"))
        if len(to) + len(cc) > 50:
            flash("At most 50 recipients.", "danger")
            return redirect(url_for("trackers.index"))
    send = action in ("send", "test")
    log_audit("EXPORT", "TRACKER_RUN_STARTED", resource_type="TrackerRun", resource_label=svc.TRACKER_LABELS[tracker],
              detail={"action": action, "to": to if send else [], "cc": cc if send else []})
    db.session.commit()
    _start(svc.run_tracker, tracker, triggered_by="test" if action == "test" else "manual", user_id=current_user.id,
           to=to if send else [], cc=cc if send else [], send=send)
    flash(("Sending" if send else "Building") + f" the {svc.TRACKER_LABELS[tracker].lower()}. "
          "If the Truein data is up to date this takes a few seconds; the first run of a month can take "
          "around 35 minutes (Truein allows one call a minute). Follow it here.", "success")
    return redirect(url_for("trackers.logs"))


@trackers_bp.route("/refresh", methods=["POST"])
@tracker_access
@limiter.limit("10 per hour")
def refresh_data():
    if _busy():
        flash("A tracker run or data refresh is already in progress. Wait for it to finish (see Logs).", "warning")
        return redirect(url_for("trackers.logs"))
    force = request.form.get("force_employees") == "1"
    log_audit("EXPORT", "TRACKER_DATA_REFRESH_STARTED", resource_type="TrackerRun", resource_label="Data refresh")
    db.session.commit()
    _start(svc.run_data_sync, "manual", current_user.id, force)
    flash("Refreshing the stored employees and attendance from Truein. Only days not stored yet are pulled.", "success")
    return redirect(url_for("trackers.logs"))


# ── Schedules ──────────────────────────────────────────────────────────────────

def _parse_month_days(raw):
    out, bad = set(), []
    for tok in [t.strip().lower() for t in (raw or "").replace(";", ",").split(",") if t.strip()]:
        if tok in ("last", "l", "0"):
            out.add(0)
        elif tok.isdigit() and 1 <= int(tok) <= 31:
            out.add(int(tok))
        else:
            bad.append(tok)
    return sorted(out), bad


def _schedule_from_form(s):
    """Validate the schedule form into `s`; returns a list of error messages (empty = ok, `s` updated)."""
    f, errors = request.form, []
    name = f.get("name", "").strip()
    tracker = f.get("tracker", "")
    frequency = f.get("frequency", "")
    if not name:
        errors.append("Give the schedule a name.")
    if tracker not in (svc.ATTENDANCE, svc.REGULARIZATION):
        errors.append("Choose which tracker this schedule sends.")
    if frequency not in {k for k, _ in svc.FREQUENCIES}:
        errors.append("Choose how often it is sent.")
    try:
        hh, mm = f.get("time", "09:00").strip().split(":")[:2]
        hour, minute = int(hh), int(mm)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError
    except ValueError:
        errors.append("Enter the time as HH:MM (India time).")
        hour, minute = s.hour or 9, s.minute or 0
    weekdays = sorted({int(x) for x in f.getlist("weekdays") if x.isdigit() and 0 <= int(x) <= 6})
    month_days, bad_days = _parse_month_days(f.get("month_days", ""))
    if bad_days:
        errors.append("Dates of the month must be numbers 1-31 or 'last': " + ", ".join(bad_days[:5]))
    if frequency in ("WEEKLY", "BIWEEKLY") and not weekdays:
        errors.append("Pick the day of the week.")
    if frequency == "DAILY" and not weekdays:
        weekdays = list(range(7))
    if frequency == "MONTHLY" and not month_days and not bad_days:
        errors.append("Enter the date(s) of the month, e.g. 1, 15 or last.")
    anchor = _form_date("anchor_date")
    if frequency == "BIWEEKLY" and not anchor:
        anchor = now_ist().date()
    to_ok, to_bad = svc.parse_recipients(f.get("to_list", ""))
    cc_ok, cc_bad = svc.parse_recipients(f.get("cc_list", ""))
    if to_bad or cc_bad:
        errors.append("These e-mail addresses look wrong: " + ", ".join((to_bad + cc_bad)[:5]))
    if len(to_ok) + len(cc_ok) > 50:
        errors.append("At most 50 recipients.")
    enabled = f.get("enabled") == "1"
    if enabled and not to_ok:
        errors.append("Add at least one address in To before switching the schedule on.")
    try:
        min_regs = int(f.get("min_regularizations") or svc.DEFAULT_MIN_REGULARIZATIONS)
        max_rows = int(f.get("mail_max_rows") or svc.DEFAULT_MAIL_MAX_ROWS)
        if not (1 <= min_regs <= 31) or not (max_rows == 0 or 10 <= max_rows <= 5000):
            raise ValueError
    except ValueError:
        errors.append("'People with at least' must be 1-31 and 'rows in the mail' 0 (all) or 10-5000.")
        min_regs, max_rows = s.min_regularizations or 5, s.mail_max_rows or 0
    active_from, active_until = _form_date("active_from"), _form_date("active_until")
    if active_from and active_until and active_until < active_from:
        errors.append("'Stop after' cannot be before 'Start from'.")
    if errors:
        return errors
    s.name, s.tracker, s.frequency, s.enabled = name, tracker, frequency, enabled
    s.weekdays = ",".join(str(n) for n in weekdays) or None
    s.month_days = ",".join(str(n) for n in month_days) or None
    s.anchor_date = anchor if frequency == "BIWEEKLY" else None
    s.hour, s.minute = hour, minute
    s.to_list, s.cc_list = ", ".join(to_ok) or None, ", ".join(cc_ok) or None
    s.min_regularizations, s.mail_max_rows = min_regs, max_rows
    s.active_from, s.active_until = active_from, active_until
    return []


def _render_schedule_form(s, is_new):
    posted = request.form if request.method == "POST" else None

    def dmy(name, saved):
        if posted is not None:          # keep what was typed when the save failed
            d = _form_date(name)
            return d.strftime("%d/%m/%Y") if d else ""
        return saved.strftime("%d/%m/%Y") if saved else ""
    month_days_text = ", ".join("last" if n == 0 else str(n) for n in svc.month_days_of(s))
    dates = {"anchor_date": dmy("anchor_date", s.anchor_date), "active_from": dmy("active_from", s.active_from),
             "active_until": dmy("active_until", s.active_until)}
    return render_template("trackers/schedule_form.html", s=s, form=posted, is_new=is_new, dates=dates,
                           month_days_text=month_days_text, frequencies=svc.FREQUENCIES,
                           weekday_names=svc.WEEKDAY_NAMES, labels=svc.TRACKER_LABELS)


def _schedule_snapshot(s):
    return {"name": s.name, "tracker": s.tracker, "enabled": s.enabled, "when": svc.describe_schedule(s),
            "to": s.to_list, "cc": s.cc_list}


@trackers_bp.route("/schedules/new", methods=["GET", "POST"])
@tracker_access
def new_schedule():
    s = TrackerSchedule(name="", tracker=svc.ATTENDANCE, enabled=False, frequency="WEEKLY", weekdays="0", hour=9,
                        minute=0, min_regularizations=svc.DEFAULT_MIN_REGULARIZATIONS,
                        mail_max_rows=svc.DEFAULT_MAIL_MAX_ROWS)
    if request.method == "POST":
        errors = _schedule_from_form(s)
        if errors:
            for e in errors:
                flash(e, "danger")
        else:
            s.created_by = s.updated_by = current_user.id
            db.session.add(s)
            db.session.flush()
            log_audit("USER_MGMT", "TRACKER_SCHEDULE_CREATED", resource_type="TrackerSchedule", resource_id=s.id,
                      resource_label=s.name, detail=_schedule_snapshot(s))
            db.session.commit()
            flash("Schedule saved." + ("" if s.enabled else " It is switched off - turn it on when you are ready."), "success")
            return redirect(url_for("trackers.index"))
    return _render_schedule_form(s, True)


@trackers_bp.route("/schedules/<int:sid>/edit", methods=["GET", "POST"])
@tracker_access
def edit_schedule(sid):
    s = db.session.get(TrackerSchedule, sid) or abort(404)
    if request.method == "POST":
        before = _schedule_snapshot(s)
        errors = _schedule_from_form(s)
        if errors:
            db.session.rollback()
            for e in errors:
                flash(e, "danger")
            s = db.session.get(TrackerSchedule, sid)
        else:
            s.updated_by = current_user.id
            log_audit("USER_MGMT", "TRACKER_SCHEDULE_UPDATED", resource_type="TrackerSchedule", resource_id=s.id,
                      resource_label=s.name, detail={"from": before, "to": _schedule_snapshot(s)})
            db.session.commit()
            flash("Schedule saved. It applies immediately.", "success")
            return redirect(url_for("trackers.index"))
    return _render_schedule_form(s, False)


@trackers_bp.route("/schedules/<int:sid>/toggle", methods=["POST"])
@tracker_access
def toggle_schedule(sid):
    s = db.session.get(TrackerSchedule, sid) or abort(404)
    if not s.enabled and not svc.parse_recipients(s.to_list)[0]:
        flash("Add at least one address in To before switching this schedule on.", "danger")
        return redirect(url_for("trackers.edit_schedule", sid=sid))
    s.enabled = not s.enabled
    s.updated_by = current_user.id
    log_audit("USER_MGMT", "TRACKER_SCHEDULE_ON" if s.enabled else "TRACKER_SCHEDULE_OFF",
              resource_type="TrackerSchedule", resource_id=s.id, resource_label=s.name)
    db.session.commit()
    flash(f"'{s.name}' is now {'ON' if s.enabled else 'OFF'}.", "success")
    return redirect(url_for("trackers.index"))


@trackers_bp.route("/schedules/<int:sid>/delete", methods=["POST"])
@tracker_access
def delete_schedule(sid):
    s = db.session.get(TrackerSchedule, sid) or abort(404)
    log_audit("USER_MGMT", "TRACKER_SCHEDULE_DELETED", resource_type="TrackerSchedule", resource_id=s.id,
              resource_label=s.name, detail=_schedule_snapshot(s))
    db.session.delete(s)
    db.session.commit()
    flash("Schedule deleted. Its past runs stay in the log.", "success")
    return redirect(url_for("trackers.index"))


@trackers_bp.route("/schedules/<int:sid>/run", methods=["POST"])
@tracker_access
@limiter.limit("20 per hour")
def run_schedule(sid):
    """Send this schedule's tracker right now, to the schedule's own To / CC."""
    s = db.session.get(TrackerSchedule, sid) or abort(404)
    if _busy():
        flash("A tracker run or data refresh is already in progress. Wait for it to finish (see Logs).", "warning")
        return redirect(url_for("trackers.logs"))
    to, cc = svc.parse_recipients(s.to_list)[0], svc.parse_recipients(s.cc_list)[0]
    if not to:
        flash("This schedule has no address in To.", "danger")
        return redirect(url_for("trackers.edit_schedule", sid=sid))
    log_audit("EXPORT", "TRACKER_RUN_STARTED", resource_type="TrackerRun", resource_label=s.name,
              detail={"schedule_id": s.id, "to": to, "cc": cc})
    db.session.commit()
    _start(svc.run_tracker, s.tracker, schedule_id=s.id, triggered_by="manual", user_id=current_user.id,
           to=to, cc=cc, send=True)
    flash(f"Sending '{s.name}' now. Follow it here.", "success")
    return redirect(url_for("trackers.logs"))


# ── Logs ───────────────────────────────────────────────────────────────────────

@trackers_bp.route("/logs")
@tracker_access
def logs():
    q = TrackerRun.query
    tracker = request.args.get("tracker", "")
    status = request.args.get("status", "")
    how = request.args.get("how", "")
    schedule_id = request.args.get("schedule_id", type=int)
    d_from, d_to = _date_arg("date_from"), _date_arg("date_to")
    if tracker in svc.TRACKER_LABELS:
        q = q.filter(TrackerRun.tracker == tracker)
    if status in ("running", "success", "failed"):
        q = q.filter(TrackerRun.status == status)
    if how in ("schedule", "manual", "test"):
        q = q.filter(TrackerRun.triggered_by == how)
    if schedule_id:
        q = q.filter(TrackerRun.schedule_id == schedule_id)
    if d_from:
        q = q.filter(TrackerRun.started_at >= dt.datetime.combine(d_from, dt.time()))
    if d_to:
        q = q.filter(TrackerRun.started_at < dt.datetime.combine(d_to + dt.timedelta(days=1), dt.time()))
    pagination = q.order_by(TrackerRun.started_at.desc()).paginate(page=request.args.get("page", 1, type=int),
                                                                   per_page=_per_page(25), error_out=False)
    names = {r.id: r.name for r in TrackerSchedule.query.all()}
    return render_template("trackers/logs.html", pagination=pagination, runs=pagination.items, pg_base=_pg_base(),
                           labels=svc.TRACKER_LABELS, schedules=TrackerSchedule.query.order_by(TrackerSchedule.name).all(),
                           f={"tracker": tracker, "status": status, "how": how, "schedule_id": schedule_id,
                              "date_from": d_from.strftime("%d/%m/%Y") if d_from else "",
                              "date_to": d_to.strftime("%d/%m/%Y") if d_to else ""},
                           running=_busy(), schedule_names=names)


@trackers_bp.route("/logs/<int:run_id>")
@tracker_access
def run_detail(run_id):
    run = db.session.get(TrackerRun, run_id) or abort(404)
    return render_template("trackers/run_detail.html", run=run, labels=svc.TRACKER_LABELS,
                           has_file=bool(_run_file(run, "file_path")), has_preview=bool(_run_file(run, "preview_path")))


def _run_file(run, attr):
    """A run's file, only if it sits inside the tracker_files folder and still exists."""
    path = getattr(run, attr) or ""
    root = os.path.abspath(svc.files_dir())
    full = os.path.abspath(path) if path else ""
    if run.is_deleted or not full or not full.startswith(root + os.sep) or not os.path.isfile(full):
        return None
    return full


@trackers_bp.route("/logs/<int:run_id>/file")
@tracker_access
def run_file(run_id):
    run = db.session.get(TrackerRun, run_id) or abort(404)
    path = _run_file(run, "file_path")
    if not path:
        flash("That file is no longer on the server.", "warning")
        return redirect(url_for("trackers.run_detail", run_id=run_id))
    log_audit("EXPORT", "TRACKER_FILE_DOWNLOADED", resource_type="TrackerRun", resource_id=run.id,
              resource_label=run.attachment_name)
    db.session.commit()
    resp = send_file(path, as_attachment=True, download_name=run.attachment_name or os.path.basename(path),
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@trackers_bp.route("/logs/<int:run_id>/preview")
@tracker_access
def run_preview(run_id):
    """The mail body as it was built, shown inside a sandboxed frame on the run page."""
    run = db.session.get(TrackerRun, run_id) or abort(404)
    path = _run_file(run, "preview_path")
    if not path:
        abort(404)
    with open(path, encoding="utf-8") as f:
        body = f.read()
    resp = current_app.response_class(body, mimetype="text/html")      # every value in it was HTML-escaped when built
    resp.headers["Cache-Control"] = "no-store"
    return resp


# ── Stored Truein data ─────────────────────────────────────────────────────────

@trackers_bp.route("/data")
@tracker_access
def data():
    site = svc.get_settings().site_name
    fetched = [r[0] for r in db.session.query(TrackerFetchDay.log_date).filter_by(site_name=site).all()]
    months = sorted({(d.year, d.month) for d in fetched}, reverse=True)
    try:
        y, m = (int(x) for x in request.args.get("month", "").split("-"))
        sel = (y, m) if (y, m) in months else None
    except ValueError:
        sel = None
    sel = sel or (months[0] if months else None)
    view = "regularization" if request.args.get("view") == "regularization" else "attendance"
    plant = request.args.get("plant", "").strip()
    qtext = request.args.get("q", "").strip()
    ctx = {"months": months, "sel": sel, "view": view, "plant": plant, "q": qtext, "site": site,
           "plants": [], "pagination": None, "rows": [], "days": [], "stats": None, "pg_base": _pg_base(),
           "codes": svc.STATUS_BUCKET}
    if sel:
        first = dt.date(sel[0], sel[1], 1)
        last_day = max(d for d in fetched if (d.year, d.month) == sel)
        days = [first + dt.timedelta(days=i) for i in range((last_day - first).days + 1)]
        ctx["plants"] = [p[0] for p in db.session.query(TrackerEmployee.site_point).filter_by(site_name=site, status="active")
                         .distinct().order_by(TrackerEmployee.site_point) if p[0]]
        emp_filters = [TrackerEmployee.site_name == site, TrackerEmployee.status == "active"]
        if plant:
            emp_filters.append(TrackerEmployee.site_point == plant)
        if qtext:
            like = f"%{qtext.replace('%', '').replace('_', '')}%"
            emp_filters.append(db.or_(TrackerEmployee.name.ilike(like), TrackerEmployee.emp_id.ilike(like)))
        emp_q = TrackerEmployee.query.filter(*emp_filters)
        ctx["days"] = days
        ctx["stats"] = {"from": first, "to": last_day,
                        "stored_days": sum(1 for d in fetched if d >= first and d <= last_day)}
        if view == "attendance":
            pagination = emp_q.order_by(TrackerEmployee.name, TrackerEmployee.emp_id).paginate(
                page=request.args.get("page", 1, type=int), per_page=_per_page(25), error_out=False)
            ids = [e.emp_id for e in pagination.items]
            cells = {}
            if ids:
                for r in TrackerAttendanceDay.query.filter(
                        TrackerAttendanceDay.site_name == site, TrackerAttendanceDay.emp_id.in_(ids),
                        TrackerAttendanceDay.att_date >= first, TrackerAttendanceDay.att_date <= last_day):
                    cells[(r.emp_id, r.att_date)] = svc.day_code(r)
            ctx["pagination"] = pagination
            ctx["rows"] = [{"e": e, "codes": [cells.get((e.emp_id, d), "") for d in days]} for e in pagination.items]
        else:
            base = (TrackerAttendanceDay.query
                    .join(TrackerEmployee, TrackerEmployee.emp_id == TrackerAttendanceDay.emp_id)
                    .filter(*emp_filters)
                    .filter(TrackerAttendanceDay.site_name == site, TrackerAttendanceDay.att_date >= first,
                            TrackerAttendanceDay.att_date <= last_day,
                            TrackerAttendanceDay.sub_status.ilike("%REG%"),
                            TrackerAttendanceDay.status.notin_(("PND", "RJT"))))
            pagination = base.order_by(TrackerAttendanceDay.att_date.desc(), TrackerEmployee.name).paginate(
                page=request.args.get("page", 1, type=int), per_page=_per_page(50), error_out=False)
            by_id = {e.emp_id: e for e in TrackerEmployee.query.filter(
                TrackerEmployee.site_name == site, TrackerEmployee.emp_id.in_([a.emp_id for a in pagination.items]))}
            ctx["pagination"] = pagination
            ctx["rows"] = [{"a": a, "e": by_id[a.emp_id]} for a in pagination.items if svc.is_regularization(a)]
    return render_template("trackers/data.html", **ctx)


# ── Settings ───────────────────────────────────────────────────────────────────

@trackers_bp.route("/settings", methods=["GET", "POST"])
@tracker_access
def settings():
    s = svc.get_settings()
    if request.method == "POST":
        errors, f = [], request.form
        try:
            hh, mm = f.get("sync_time", "03:00").strip().split(":")[:2]
            hour, minute = int(hh), int(mm)
            if not (0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
        except ValueError:
            errors.append("Enter the refresh time as HH:MM (India time).")
            hour, minute = s.sync_hour, s.sync_minute
        try:
            refresh_hours = int(f.get("employee_refresh_hours") or 24)
            keep_days = int(f.get("file_keep_days") or 0)
            if not (1 <= refresh_hours <= 720) or not (0 <= keep_days <= 3650):
                raise ValueError
        except ValueError:
            errors.append("Employee list refresh must be 1-720 hours and keep files 0-3650 days.")
            refresh_hours, keep_days = s.employee_refresh_hours, s.file_keep_days
        site = f.get("site_name", "").strip()
        from_name = f.get("from_name", "").strip()
        signature = "\n".join(x.strip() for x in f.get("signature", "").splitlines() if x.strip())
        if not site:
            errors.append("The Truein site name cannot be blank.")
        if not from_name:
            errors.append("The sender name cannot be blank.")
        if errors:
            for e in errors:
                flash(e, "danger")
        else:
            before = {"site": s.site_name, "sync": [s.sync_enabled, s.sync_hour, s.sync_minute],
                      "from": s.from_name, "signature": s.signature}
            s.site_name, s.sync_enabled, s.sync_hour, s.sync_minute = site, f.get("sync_enabled") == "1", hour, minute
            s.employee_refresh_hours, s.file_keep_days = refresh_hours, keep_days
            s.from_name, s.signature = from_name, signature
            s.updated_by = current_user.id
            log_audit("USER_MGMT", "TRACKER_SETTINGS_UPDATED", resource_type="TrackerSettings", resource_id=s.id,
                      resource_label="Tracker settings", detail={"from": before, "to": {
                          "site": s.site_name, "sync": [s.sync_enabled, s.sync_hour, s.sync_minute],
                          "from": s.from_name, "signature": s.signature}})
            db.session.commit()
            flash("Settings saved. They apply immediately.", "success")
            return redirect(url_for("trackers.settings"))
    return render_template("trackers/settings.html", s=s, next_sync=svc.next_sync(s))


# ── Plant contacts (Business Head overrides) ───────────────────────────────────

@trackers_bp.route("/contacts", methods=["GET", "POST"])
@tracker_access
def contacts():
    site = svc.get_settings().site_name
    plants = sorted({p[0] for p in db.session.query(TrackerEmployee.site_point).filter_by(site_name=site, status="active")
                     if p[0] and svc.norm_key(p[0]) not in {svc.norm_key(x) for x in svc.NON_PLANT_SITE_POINTS}},
                    key=str.lower)
    if request.method == "POST":
        existing = {c.plant_key: c for c in TrackerPlantContact.query.all()}
        changed = 0
        for i, plant in enumerate(plants):
            bh = request.form.get(f"bh_{i}", "").strip()[:200]
            mgr = request.form.get(f"mgr_{i}", "").strip()[:200]
            if mgr and not svc.parse_recipients(mgr)[0]:
                flash(f"'{mgr}' is not a valid e-mail address (plant {plant}).", "danger")
                return redirect(url_for("trackers.contacts"))
            key, row = svc.norm_key(plant), existing.get(svc.norm_key(plant))
            if not bh and not mgr:
                if row is not None:
                    db.session.delete(row)
                    changed += 1
            elif row is None:
                db.session.add(TrackerPlantContact(plant_key=key, plant_name=plant, bh_name=bh or None,
                                                   manager_email=mgr or None, updated_by=current_user.id))
                changed += 1
            elif (row.bh_name or "") != bh or (row.manager_email or "") != mgr:
                row.bh_name, row.manager_email, row.updated_by = bh or None, mgr or None, current_user.id
                changed += 1
        if changed:
            log_audit("USER_MGMT", "TRACKER_CONTACTS_UPDATED", resource_type="TrackerPlantContact",
                      resource_label=f"{changed} plant contact(s)")
        db.session.commit()
        flash(f"Saved ({changed} change{'s' if changed != 1 else ''}).", "success")
        return redirect(url_for("trackers.contacts"))
    resolver = svc.PlantContacts()
    rows = []
    for i, plant in enumerate(plants):
        bh, mgr, source = resolver.lookup(plant)
        over = resolver.override.get(svc.norm_key(plant))
        rows.append({"i": i, "plant": plant, "bh": bh, "mgr": mgr, "source": source,
                     "o_bh": over.bh_name if over else "", "o_mgr": over.manager_email if over else ""})
    return render_template("trackers/contacts.html", rows=rows)
