import calendar
import json
import os
import secrets
from datetime import UTC, date, datetime, timedelta

import stripe
from flask import Response, abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_babel import gettext as _
from flask_login import current_user, login_required, login_user, logout_user

from app import db, limiter
from app.forms import ICalFeedForm, LoginForm
from app.models import (
    Apartment,
    AuditLog,
    CleaningAccess,
    Coupon,
    ICalFeed,
    Notification,
    Reservation,
    Testimonial,
    User,
)
from app.routes import bp
from app.routes.helpers import (
    create_balance_payment_session,
    create_tourist_tax_payment_session,
    get_apartment,
    get_reservation_amounts,
    get_stay_payment_breakdown,
)

# ── Auth ─────────────────────────────────────────────────────────────────────


def admin_audit_log(
    action: str, entity_type: str | None = None, entity_id: int | None = None, details: str | None = None
) -> None:
    log = AuditLog(
        action=action,
        entity_type=entity_type,
        entity_id=entity_id,
        admin_user=current_user.username,
        details=details,
        ip_address=request.remote_addr,
    )
    db.session.add(log)
    db.session.commit()


def push_notification(title: str, message: str, category: str = 'info', link: str | None = None) -> None:
    notif = Notification(title=title, message=message, category=category, link=link)
    db.session.add(notif)
    db.session.commit()


@bp.route('/login', methods=['GET', 'POST'])
@limiter.limit('10 per minute')
def login() -> Response | str:
    form = LoginForm()
    if form.validate_on_submit():
        user = User.query.filter_by(username=form.username.data).first()
        if user and user.check_password(form.password.data):
            login_user(user)
            flash('Welcome back!', 'success')
            return redirect(url_for('routes.admin_dashboard'))
        flash('Invalid username or password.', 'danger')
    return render_template('login.html', form=form)


@bp.route('/logout')
@login_required
def logout() -> Response | str:
    logout_user()
    flash('You have been logged out.', 'info')
    return redirect(url_for('routes.home'))


# ── Admin Dashboard ──────────────────────────────────────────────────────────


def _add_months(d: date, months: int) -> date:
    """Return the date `months` months after `d`, clamping the day to the target month."""
    total = d.month - 1 + months
    year = d.year + total // 12
    month = total % 12 + 1
    day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _occupancy_rate(reservations, window_start: date, window_end: date) -> float:
    """Occupancy rate = % of available nights in [window_start, window_end) covered by a booking.

    Only the portion of each stay that falls inside the window counts, so stays
    starting before/after the window (or spanning its edges) don't skew the
    number. Cancelled reservations are ignored. Stays flagged stats_excluded
    (friends/family) are removed from BOTH sides: neither counted as occupied
    nor as available inventory.
    """
    total_nights = (window_end - window_start).days

    occupied = set()
    excluded = set()
    for r in reservations:
        if r.status != 'confirmed':
            continue
        overlap_start = max(r.check_in, window_start)
        overlap_end = min(r.check_out, window_end)
        if overlap_end > overlap_start:
            target = excluded if r.stats_excluded else occupied
            day = overlap_start
            while day < overlap_end:
                target.add(day)
                day += timedelta(days=1)

    available = total_nights - len(excluded - occupied)
    return round(len(occupied) / available * 100, 1) if available else 0


@bp.route('/admin')
@login_required
def admin_dashboard() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    today = date.today()
    month_start = today.replace(day=1)
    year_start = today.replace(month=1, day=1)
    occupancy_end = _add_months(today, 3)

    # Operational ledger: only upcoming/current reservations (check_out >= today).
    # Past stays (check_out < today) are moved to /admin/history to keep the
    # dashboard focused on what needs action. Cancelled are never displayed.
    reservations = (
        Reservation.query.filter(Reservation.status != 'cancelled', Reservation.check_out >= today)
        .order_by(Reservation.check_in.asc())
        .all()
    )

    # For occupancy we still want confirmed stays in the forward window only.
    confirmed = [r for r in reservations if r.status == 'confirmed']
    cancelled_count = Reservation.query.filter_by(status='cancelled').count()
    pending = [r for r in reservations if r.status == 'pending']

    monthly_confirmed = [r for r in confirmed if r.check_in >= month_start and not r.stats_excluded]
    monthly_revenue = sum(r.total_price for r in monthly_confirmed)

    yearly_confirmed = [r for r in confirmed if r.check_in >= year_start and not r.stats_excluded]
    yearly_revenue = sum(r.total_price for r in yearly_confirmed)

    source_counts = {}
    for r in confirmed:
        src = r.source or 'direct'
        source_counts[src] = source_counts.get(src, 0) + 1

    today_checkins = [r for r in confirmed if r.check_in == today]
    today_checkouts = [r for r in confirmed if r.check_out == today]
    upcoming = [r for r in confirmed if r.check_in > today][:5]
    in_house = [r for r in confirmed if r.check_in <= today <= r.check_out]

    pending_questura = Reservation.query.filter(
        Reservation.questura_status.in_([None, 'pending']),
        Reservation.status == 'confirmed',
        Reservation.check_in <= today,
    ).count()

    occupancy_rate = _occupancy_rate(reservations, today, occupancy_end)

    # Past stays count for the History link badge
    past_count = Reservation.query.filter(Reservation.status != 'cancelled', Reservation.check_out < today).count()
    past_revenue = sum(
        r.total_price
        for r in Reservation.query.filter(Reservation.status == 'confirmed', Reservation.check_out < today).all()
        if not r.is_block and not r.stats_excluded
    )

    dashboard_data = {
        'total': len(reservations),
        'confirmed': len(confirmed),
        'cancelled': cancelled_count,
        'pending': len(pending),
        'monthly_revenue': monthly_revenue,
        'yearly_revenue': yearly_revenue,
        'monthly_bookings': len(monthly_confirmed),
        'occupancy_rate': occupancy_rate,
        'source_counts': source_counts,
        'today_checkins': len(today_checkins),
        'today_checkouts': len(today_checkouts),
        'in_house': len(in_house),
        'pending_questura': pending_questura,
        'past_count': past_count,
        'past_revenue': past_revenue,
    }

    now = datetime.utcnow()
    return render_template(
        'admin_dashboard.html',
        reservations=reservations,
        data=dashboard_data,
        today=today,
        now=now,
        upcoming=upcoming,
        in_house=in_house,
    )


@bp.route('/admin/history')
@bp.route('/admin/analytics')
@login_required
def admin_history() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    today = date.today()
    page = request.args.get('page', 1, type=int)
    source_filter = request.args.get('source', 'all')
    year_filter = request.args.get('year', type=int)
    status_filter = request.args.get('status', 'all')  # all | confirmed | cancelled

    # Base query: past stays only (check_out < today). Include cancelled so
    # orphan-cancelled Airbnb stays (bug: past stays were cancelled because
    # the feed only shows future dates) remain visible and restorable.
    base_q = Reservation.query.filter(Reservation.check_out < today)
    if status_filter == 'confirmed':
        base_q = base_q.filter(Reservation.status == 'confirmed')
    elif status_filter == 'cancelled':
        base_q = base_q.filter(Reservation.status == 'cancelled')
    elif status_filter == 'pending':
        base_q = base_q.filter(Reservation.status == 'pending')
    # else 'all' → no status filter (shows confirmed+cancelled+pending)

    # Distinct years / sources for filter dropdowns (from all past regardless of status)
    all_past_for_years = Reservation.query.filter(Reservation.check_out < today).all()
    years = sorted({r.check_in.year for r in all_past_for_years}, reverse=True)
    sources = sorted({(r.source or 'direct') for r in all_past_for_years})

    # Counters for the status tabs
    status_counts = {
        'all': len(all_past_for_years),
        'confirmed': sum(1 for r in all_past_for_years if r.status == 'confirmed'),
        'cancelled': sum(1 for r in all_past_for_years if r.status == 'cancelled'),
        'pending': sum(1 for r in all_past_for_years if r.status == 'pending'),
    }

    # Apply source/year filters on top of status filter
    filtered_q = base_q
    if source_filter != 'all':
        filtered_q = filtered_q.filter(Reservation.source == source_filter)
    if year_filter:
        year_start = date(year_filter, 1, 1)
        year_end = date(year_filter + 1, 1, 1)
        filtered_q = filtered_q.filter(Reservation.check_in >= year_start, Reservation.check_in < year_end)

    pagination = filtered_q.order_by(Reservation.check_in.desc()).paginate(page=page, per_page=25, error_out=False)

    # ── Aggregates for the filtered set ──────────────────────────────────
    # For accurate financial stats we exclude calendar blocks (is_block=True) — they have no revenue —
    # and stays flagged stats_excluded (friends/family kept as rows but out of all stats).
    all_filtered = filtered_q.all()
    all_filtered_confirmed = [r for r in all_filtered if r.status == 'confirmed' and not r.is_block and not r.stats_excluded]

    filtered_revenue = sum(r.total_price for r in all_filtered_confirmed)
    filtered_nights = sum(r.nights for r in all_filtered_confirmed)
    filtered_avg_nightly = round(filtered_revenue / filtered_nights, 2) if filtered_nights else 0
    filtered_avg_stay = round(filtered_nights / len(all_filtered_confirmed), 1) if all_filtered_confirmed else 0

    # ── Global past aggregates (unfiltered, for the top cards) ────────────
    # Stats are always over confirmed past only (blocks excluded) — regardless of current filters,
    # so the header cards remain stable while the table is filtered.
    all_past = Reservation.query.filter(Reservation.status == 'confirmed', Reservation.check_out < today).all()
    all_confirmed = [r for r in all_past if not r.is_block and not r.stats_excluded]
    total_revenue = sum(r.total_price for r in all_confirmed)
    total_nights = sum(r.nights for r in all_confirmed)
    avg_nightly = round(total_revenue / total_nights, 2) if total_nights else 0
    avg_stay = round(total_nights / len(all_confirmed), 1) if all_confirmed else 0
    total_paid = sum(1 for r in all_confirmed if r.payment_status == 'paid')
    total_unpaid = len(all_confirmed) - total_paid

    # Occupancy over the last 12 months (or from earliest check_in to today if shorter).
    # occupancy_base keeps stats_excluded rows: _occupancy_rate removes them from
    # both numerator and denominator. Revenue stats above already exclude them.
    occupancy_base = Reservation.query.filter(Reservation.status == 'confirmed', Reservation.check_out < today).all()
    excluded_count = sum(1 for r in occupancy_base if r.stats_excluded)
    if all_confirmed:
        earliest = min(r.check_in for r in all_confirmed)
        twelve_months_ago = _add_months(today, -12)
        occ_start = max(earliest, twelve_months_ago)
        occupancy_12m = _occupancy_rate(occupancy_base, occ_start, today)
        occupancy_all = _occupancy_rate(occupancy_base, earliest, today)
    else:
        occupancy_12m = 0
        occupancy_all = 0

    # Source breakdown for all past (confirmed only)
    source_counts = {}
    for r in all_confirmed:
        src = r.source or 'direct'
        source_counts[src] = source_counts.get(src, 0) + 1
    source_revenue = {}
    for r in all_confirmed:
        src = r.source or 'direct'
        source_revenue[src] = source_revenue.get(src, 0) + (r.total_price or 0)

    # Monthly breakdown (filtered confirmed only)
    from collections import defaultdict

    monthly_data = defaultdict(lambda: {'count': 0, 'nights': 0, 'revenue': 0.0})
    for r in all_filtered_confirmed:
        key = r.check_in.strftime('%Y-%m')
        monthly_data[key]['count'] += 1
        monthly_data[key]['nights'] += r.nights
        monthly_data[key]['revenue'] += r.total_price or 0

    monthly_breakdown = []
    for month_key in sorted(monthly_data.keys(), reverse=True):
        d = monthly_data[month_key]
        monthly_breakdown.append({
            'month': month_key,
            'count': d['count'],
            'nights': d['nights'],
            'revenue': round(d['revenue'], 2),
            'avg_nightly': round(d['revenue'] / d['nights'], 2) if d['nights'] else 0,
        })

    # Detect orphan-cancelled past OTA stays that can be restored (the bug this fixes)
    restorable_count = Reservation.query.filter(
        Reservation.status == 'cancelled',
        Reservation.check_out < today,
        Reservation.source.in_(['airbnb', 'booking', 'booking_com', 'vrbo']),
        Reservation.is_block.is_(False),
    ).count()

    return render_template(
        'admin_history.html',
        reservations=pagination,
        filtered_revenue=filtered_revenue,
        filtered_nights=filtered_nights,
        filtered_avg_nightly=filtered_avg_nightly,
        filtered_avg_stay=filtered_avg_stay,
        filtered_count=len(all_filtered_confirmed),
        total_revenue=total_revenue,
        total_nights=total_nights,
        avg_nightly=avg_nightly,
        avg_stay=avg_stay,
        total_paid=total_paid,
        total_unpaid=total_unpaid,
        occupancy_12m=occupancy_12m,
        occupancy_all=occupancy_all,
        excluded_count=excluded_count,
        source_counts=source_counts,
        source_revenue=source_revenue,
        monthly_breakdown=monthly_breakdown,
        years=years,
        sources=sources,
        source_filter=source_filter,
        year_filter=year_filter,
        status_filter=status_filter,
        status_counts=status_counts,
        restorable_count=restorable_count,
        today=today,
    )


@bp.route('/admin/history/restore/<int:res_id>', methods=['POST'])
@login_required
def admin_history_restore(res_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    res = Reservation.query.get_or_404(res_id)
    if res.status != 'cancelled':
        flash(f'Reservation #{res_id} is not cancelled.', 'warning')
        return redirect(url_for('routes.admin_history'))
    res.status = 'confirmed'
    db.session.commit()
    admin_audit_log('restore_reservation', 'Reservation', res_id, 'Restored cancelled past reservation from History')
    flash(f'Reservation #{res_id} ({res.guest_name} {res.check_in} → {res.check_out}) restored to confirmed.', 'success')
    return redirect(url_for('routes.admin_history', status=request.args.get('status', 'all')))


@bp.route('/admin/history/restore-all-cancelled', methods=['POST'])
@login_required
def admin_history_restore_all() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    today = date.today()
    q = Reservation.query.filter(
        Reservation.status == 'cancelled',
        Reservation.check_out < today,
        Reservation.source.in_(['airbnb', 'booking', 'booking_com', 'vrbo']),
        Reservation.is_block.is_(False),
    )
    # Optional source filter
    src = request.form.get('source')
    if src and src != 'all':
        q = q.filter(Reservation.source == src)
    to_restore = q.all()
    for r in to_restore:
        r.status = 'confirmed'
    db.session.commit()
    admin_audit_log('bulk_restore', 'Reservation', None, f'Restored {len(to_restore)} cancelled past OTA reservations')
    flash(f'Restored {len(to_restore)} cancelled past reservation(s) to confirmed. Review revenue in History.', 'success')
    return redirect(url_for('routes.admin_history'))


@bp.route('/admin/history/delete/<int:res_id>', methods=['POST'])
@login_required
def admin_history_delete(res_id: int) -> Response | str:
    """Permanently delete a single past stay from History (any source).

    Unlike the dashboard delete (OTA-only), this allows cleaning test,
    duplicate or junk rows — including direct ones — so the list shows
    only real reservations. Guards:
    - only past stays (check_out < today); upcoming ones use Cancel/Delete on the dashboard.
    - stays with an issued fiscal receipt (ricevuta) cannot be deleted.
    - linked payout rows (Earning) are kept for Finance but unlinked.
    """
    if not current_user.is_admin:
        abort(403)

    def _back():
        args = {'status': request.args.get('status', 'all')}
        if request.args.get('source'):
            args['source'] = request.args.get('source')
        if request.args.get('year'):
            args['year'] = request.args.get('year')
        if request.args.get('page'):
            args['page'] = request.args.get('page')
        return redirect(url_for('routes.admin_history', **args))

    res = Reservation.query.get_or_404(res_id)
    if res.check_out >= date.today():
        flash('Only past stays can be deleted from History. Use Cancel/Delete on the dashboard for upcoming ones.', 'warning')
        return _back()

    if res.receipt:
        flash(
            f"Cannot delete #{res_id}: fiscal receipt {res.receipt.receipt_number} was issued — "
            'receipts must be kept for tax records.',
            'danger',
        )
        return _back()

    from app.models import CleaningAccess, Earning, QuesturaLog, Ross1000Log

    QuesturaLog.query.filter_by(reservation_id=res_id).delete()
    Ross1000Log.query.filter_by(reservation_id=res_id).delete()
    Earning.query.filter_by(reservation_id=res_id).update({'reservation_id': None})
    CleaningAccess.query.filter_by(reservation_id=res_id).update({'reservation_id': None})
    label = f'{res.guest_name} {res.check_in} → {res.check_out} ({res.source})'
    db.session.delete(res)
    db.session.commit()
    admin_audit_log('delete_history_reservation', 'Reservation', res_id, f'Deleted past stay {label} from History')
    flash(f'Past stay #{res_id} ({label}) permanently deleted. Payout data (Earnings) is kept.', 'success')
    return _back()


@bp.route('/admin/history/toggle-stats/<int:res_id>', methods=['POST'])
@login_required
def admin_history_toggle_stats(res_id: int) -> Response | str:
    """Flag/unflag a stay as excluded from stats (friends/family kept as rows).

    The row stays visible everywhere (dashboard/history/compliance) but its
    nights and revenue no longer count in avg/nightly, occupancy (numerator
    AND denominator) and finance aggregates. Questura/ROSS1000/tourist-tax
    are unaffected — guests were physically present.
    """
    if not current_user.is_admin:
        abort(403)

    def _back():
        args = {'status': request.args.get('status', 'all')}
        if request.args.get('source'):
            args['source'] = request.args.get('source')
        if request.args.get('year'):
            args['year'] = request.args.get('year')
        if request.args.get('page'):
            args['page'] = request.args.get('page')
        return redirect(url_for('routes.admin_history', **args))

    res = Reservation.query.get_or_404(res_id)
    res.stats_excluded = not res.stats_excluded
    db.session.commit()
    state = 'excluded from' if res.stats_excluded else 'included back in'
    admin_audit_log('toggle_stats_excluded', 'Reservation', res_id, f'Stay {state} stats')
    flash(f'Reservation #{res_id} ({res.guest_name} {res.check_in} → {res.check_out}) {state} stats.', 'success')
    return _back()


@bp.route('/admin/calendar')
@login_required
def admin_calendar() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    return render_template('admin_calendar.html')


@bp.route('/admin/pricing', methods=['GET', 'POST'])
@login_required
def admin_pricing() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    apartment = Apartment.query.first()
    if not apartment:
        apartment = Apartment(price_per_night=130.00)
        db.session.add(apartment)
        db.session.commit()

    if request.method == 'POST':
        new_price = request.form.get('price_per_night')
        if new_price:
            try:
                apartment.price_per_night = float(new_price)
                db.session.commit()
                admin_audit_log('update_price', 'Apartment', apartment.id, f'Price set to \u20ac{new_price}')
                flash('Nightly base rate updated successfully!', 'success')
            except ValueError:
                flash('Invalid price format entered.', 'danger')
            return redirect(url_for('routes.admin_pricing'))

    all_coupons = Coupon.query.all()
    return render_template('admin_pricing.html', apartment=apartment, coupons=all_coupons)


@bp.route('/admin/earnings', methods=['GET', 'POST'])
@login_required
def admin_earnings() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    from app.models import Earning

    result = None
    error = None
    sample = request.args.get('sample') == '1'
    stored = Earning.query.order_by(Earning.payout_date.desc(), Earning.start_date.desc()).all()

    # compute stored totals for GET view
    stored_totals = None
    if stored:
        from collections import defaultdict as _dd
        _gross = sum(e.gross_earnings for e in stored)
        _amount = sum(e.amount for e in stored)
        _service = sum(e.service_fee for e in stored)
        _with = sum(e.withholding for e in stored)
        _net = sum(e.net for e in stored)
        _nights = sum(e.nights or 0 for e in stored)
        stored_totals = dict(count=len(stored), gross=_gross, amount=_amount, service=_service, withholding=_with, net=_net, nights=_nights,
                             avg_net_night=(_net/_nights if _nights else 0), avg_gross_night=(_gross/_nights if _nights else 0))

    if request.method == 'POST':
        # handle sync button — same rules as upload: link + push name/dates/guests/net.
        # (Cancellations need the arrivals file, so cancelled stays are link-only here.)
        if request.form.get('action') == 'sync':
            synced = 0
            updated = 0
            for e in stored:
                raw = e.raw_json or {}
                res = None
                if e.reservation_id:
                    res = Reservation.query.get(e.reservation_id)
                if not res:
                    res = Reservation.query.filter_by(external_uid=e.confirmation_code).first()
                    if not res and e.guest_name and e.start_date:
                        res = Reservation.query.filter(
                            Reservation.check_in == e.start_date,
                            Reservation.check_out == e.end_date,
                            Reservation.status != 'cancelled',
                            Reservation.source.in_(('airbnb', 'booking', 'booking_com', 'vrbo')),
                        ).first()
                        if not res:
                            res = Reservation.query.filter(
                                Reservation.check_in == e.start_date,
                                Reservation.check_out == e.end_date,
                                Reservation.status != 'cancelled',
                            ).first()
                        if not res:
                            try:
                                first = e.guest_name.split()[0]
                                res = Reservation.query.filter(
                                    Reservation.guest_name.ilike(f"%{first}%"),
                                    Reservation.check_in == e.start_date,
                                ).first()
                            except Exception:
                                res = None
                    if res and not e.reservation_id:
                        e.reservation_id = res.id
                        synced += 1
                if res:
                    # Cancelled stay (e.g. kept no-show penalty): keep the link only,
                    # never push stay data or resurrect — the arrivals file decides.
                    if res.status == 'cancelled':
                        continue
                    changed = False
                    if e.guest_name and res.guest_name != e.guest_name and (not res.guest_name or 'Airbnb Guest' in res.guest_name or 'Booking Guest' in res.guest_name or 'Guest' in res.guest_name and len(res.guest_name) < 30):
                        res.guest_name = e.guest_name
                        if not res.guest_first_name and ' ' in e.guest_name:
                            parts = e.guest_name.split()
                            res.guest_first_name = parts[0]
                            res.guest_surname = ' '.join(parts[1:])
                        changed = True
                    if e.start_date and res.check_in != e.start_date:
                        res.check_in = e.start_date
                        changed = True
                    if e.end_date and res.check_out != e.end_date:
                        res.check_out = e.end_date
                        changed = True
                    if e.net and (not res.total_price or abs(res.total_price - e.net) > 1.0):
                        res.total_price = round(e.net, 2)
                        res.amount_paid = round(e.net, 2)
                        res.payment_status = 'paid'
                        if res.status == 'pending':
                            res.status = 'confirmed'
                        if not res.external_uid:
                            res.external_uid = e.confirmation_code
                        changed = True
                    # Guest counts from the arrivals report (stored in raw_json)
                    _ad = raw.get('adults') or 0
                    if _ad and (res.num_adults != _ad or (res.num_guests or 0) != (raw.get('guests') or 0)):
                        res.num_adults = _ad
                        res.num_children = raw.get('children', 0) or 0
                        res.num_guests = raw.get('guests') or res.num_guests
                        changed = True
                    if changed:
                        updated += 1
            db.session.commit()
            if synced or updated:
                flash(f'Synced {synced} links and updated {updated} reservations (name/dates/guests/net → Dashboard revenue).', 'success')
            else:
                flash(f'No new links — {len(stored)} earnings already synced.', 'info')
            return redirect(url_for('routes.admin_earnings'))

        csv_text = request.form.get('csv_text', '').strip()
        f = request.files.get('csv_file')
        raw = None
        filename = None
        if f and f.filename:
            try:
                raw = f.read()
                filename = f.filename
            except Exception as e:
                error = f'Failed to read file: {e}'
        elif csv_text:
            raw = csv_text.encode('utf-8')
            filename = 'pasted.csv'
        else:
            error = 'Please upload a CSV file or paste CSV text.'

        if raw is not None and not error:
            try:
                # Auto-detect platform from CSV headers (or .xls magic/filename)
                is_xls = False
                if isinstance(raw, bytes):
                    if raw[:4] == b'\xd0\xcf\x11\xe0' or (filename or '').lower().endswith(('.xls', '.xlsx')):
                        is_xls = True
                text_sample = '' if is_xls else (raw[:4000].decode('utf-8', errors='ignore') if isinstance(raw, bytes) else raw[:4000])
                is_booking_reservations = is_xls or ('di prenotazione' in text_sample and 'Importo commissione' in text_sample)
                is_booking = 'Tipologia' in text_sample or ('Numero prenotazione' in text_sample and 'Importo commissione' not in text_sample)

                if is_booking_reservations:
                    from app.services.booking_reservations import parse_reservations_report as parse_booking_res
                    result = parse_booking_res(raw, filename or '')
                    platform = 'booking'
                    result['report'] = 'reservations'
                elif is_booking:
                    from app.services.booking_earnings import parse_earnings_csv as parse_booking_csv
                    result = parse_booking_csv(raw)
                    platform = 'booking'
                    result['report'] = 'earnings'
                else:
                    from app.services.airbnb_earnings import parse_earnings_csv as parse_airbnb_csv
                    result = parse_airbnb_csv(raw)
                    platform = 'airbnb'
                    result['report'] = 'earnings'

                result['filename'] = filename
                result['platform'] = platform
                if result['totals']['count'] == 0:
                    error = 'No reservations found — check the file format (Airbnb / Booking Earnings CSV, or Booking Reservations .xls).'
                    result = None
                else:
                    # store to DB + auto-sync to Reservation
                    do_store = request.form.get('store') != '0'
                    if do_store:
                        stored_new = 0
                        synced_new = 0
                        cancelled_marked = 0
                        cancelled_earnings_deleted = 0
                        cancelled_earnings_kept = 0
                        is_res_report = result.get('report') == 'reservations'
                        _ota_sources = ('airbnb', 'booking', 'booking_com', 'vrbo')
                        # Stay dates that still have a live booking in this upload: a
                        # cancelled row for the same dates must not cancel the new one.
                        active_date_pairs = {
                            (e.get('start'), e.get('end'))
                            for e in result['per_code']
                            if not e.get('is_cancelled') and e.get('start') and e.get('end')
                        }
                        for entry in result['per_code']:
                            code = entry['code']
                            if entry.get('is_cancelled'):
                                # Stay didn't happen → cancel the reservation. Money follows
                                # payout evidence (arrivals has NO free/paid-cancel signal):
                                # delete only arrivals-sourced estimates; keep real Finance
                                # payouts (e.g. non-refundable / no-show penalties).
                                earn = Earning.query.filter_by(platform=platform, confirmation_code=code).first()
                                if earn:
                                    _raw = earn.raw_json or {}
                                    _src = _raw.get('report') or ''
                                    if not _src:
                                        # legacy rows pre-tag: arrivals estimates carry cedolare_est
                                        _src = 'reservations' if _raw.get('cedolare_est') is not None else 'earnings'
                                    if _src == 'reservations':
                                        db.session.delete(earn)
                                        cancelled_earnings_deleted += 1
                                    else:
                                        cancelled_earnings_kept += 1
                                res = Reservation.query.filter_by(external_uid=code).first()
                                if not res and entry.get('start') and entry.get('end'):
                                    pair = (entry['start'], entry['end'])
                                    if pair not in active_date_pairs:
                                        res = Reservation.query.filter(
                                            Reservation.check_in == entry['start'],
                                            Reservation.check_out == entry['end'],
                                            Reservation.status != 'cancelled',
                                            Reservation.source.in_(_ota_sources),
                                        ).first()
                                if res and res.status != 'cancelled':
                                    res.status = 'cancelled'
                                    cancelled_marked += 1
                                continue
                            # try find existing
                            earn = Earning.query.filter_by(platform=platform, confirmation_code=code).first()
                            if not earn:
                                earn = Earning(platform=platform, confirmation_code=code)
                                db.session.add(earn)
                                stored_new += 1
                            earn.guest_name = entry.get('guest')
                            earn.listing = entry.get('listing') or ''
                            earn.start_date = entry.get('start')
                            earn.end_date = entry.get('end')
                            earn.payout_date = entry.get('payout_date') or entry.get('start')
                            earn.booking_date = entry.get('booking_date')
                            earn.nights = entry.get('nights')
                            earn.currency = entry.get('currency', 'EUR') or 'EUR'

                            if platform == 'airbnb':
                                earn.amount = entry.get('amount', 0) or 0
                                earn.service_fee = entry.get('service', 0) or 0
                                earn.cleaning_fee = entry.get('cleaning', 0) or 0
                                earn.gross_earnings = entry.get('gross', 0) or 0
                                earn.airbnb_tax = entry.get('airbnb_tax', 0) or 0
                                earn.withholding = entry.get('withholding', 0) or 0
                                earn.net = entry.get('net', 0) or 0
                            elif is_res_report:  # booking arrivals .xls: estimates (Finance overwrites exact)
                                earn.amount = entry.get('payout_est', 0) or 0  # bank before withholding
                                earn.service_fee = round(abs(entry.get('commission', 0)) + abs(entry.get('vat', 0)) + abs(entry.get('transaction', 0)), 2)
                                earn.cleaning_fee = 0
                                earn.gross_earnings = entry.get('gross', 0) or 0
                                earn.airbnb_tax = 0
                                earn.withholding = entry.get('withholding', 0) or 0  # -cedolare est
                                earn.net = entry.get('net', 0) or 0  # == Finance Netto est
                            else:  # booking finance earnings CSV (exact file values)
                                _g = entry.get('gross', 0) or 0
                                _c = abs(entry.get('commission', 0)) or 0
                                _v = abs(entry.get('vat', 0)) or 0
                                _t = abs(entry.get('transaction', 0)) or 0
                                earn.amount = round(_g - _c - _v - _t, 2)  # bank before withholding
                                earn.service_fee = round(_c + _v + _t, 2)
                                earn.cleaning_fee = 0
                                earn.gross_earnings = _g
                                earn.airbnb_tax = 0
                                earn.withholding = entry.get('withholding', 0) or 0
                                earn.net = entry.get('net', 0) or 0  # file Netto

                            # JSON-safe raw (dates -> ISO strings)
                            def _j(v):
                                from datetime import date as _d, datetime as _dt
                                if isinstance(v, (_d, _dt)):
                                    return v.isoformat()
                                if isinstance(v, dict):
                                    return {k: _j(x) for k, x in v.items()}
                                if isinstance(v, list):
                                    return [_j(x) for x in v]
                                return v
                            earn.raw_json = _j(entry)
                            # JSON-safe raw (dates → ISO strings)
                            def _j(v):
                                from datetime import date as _d, datetime as _dt
                                if isinstance(v, (_d, _dt)):
                                    return v.isoformat()
                                if isinstance(v, dict):
                                    return {k: _j(x) for k, x in v.items()}
                                if isinstance(v, list):
                                    return [_j(x) for x in v]
                                return v
                            earn.raw_json = _j(entry)
                            earn.raw_json['report'] = result.get('report', 'earnings')
                            earn.raw_json['estimated'] = bool(is_res_report)
                            # auto-sync to reservation — update name/dates/financials so Dashboard revenue shows
                            def _find_reservation(code, guest, start, end):
                                r = Reservation.query.filter_by(external_uid=code).first()
                                if r:
                                    return r
                                if guest and start and end:
                                    # prefer OTA rows on exact dates (iCal imports), skip cancelled,
                                    # fall back to any source only if no OTA row matches
                                    r = Reservation.query.filter(
                                        Reservation.check_in == start,
                                        Reservation.check_out == end,
                                        Reservation.status != 'cancelled',
                                        Reservation.source.in_(_ota_sources),
                                    ).first()
                                    if r:
                                        return r
                                    r = Reservation.query.filter(
                                        Reservation.check_in == start,
                                        Reservation.check_out == end,
                                        Reservation.status != 'cancelled',
                                    ).first()
                                    if r:
                                        return r
                                    try:
                                        first = guest.split()[0]
                                        r = Reservation.query.filter(
                                            Reservation.guest_name.ilike(f"%{first}%"),
                                            Reservation.check_in == start,
                                        ).first()
                                        if r:
                                            return r
                                    except Exception:
                                        pass
                                return None

                            if not earn.reservation_id:
                                res = _find_reservation(code, earn.guest_name, earn.start_date, earn.end_date)
                                if res:
                                    earn.reservation_id = res.id
                                    synced_new += 1
                                else:
                                    # No reservation yet — keep earning unlinked (user may have deleted/never imported). Don't auto-create to avoid ghost bookings.
                                    res = None
                            else:
                                res = Reservation.query.get(earn.reservation_id)

                            # If linked, sync fields so Dashboard revenue + guest list are correct
                            if res:
                                changed = False
                                # Name: only overwrite generic "Airbnb Guest (CODE)" or empty
                                if earn.guest_name and res.guest_name != earn.guest_name:
                                    if not res.guest_name or 'Airbnb Guest' in res.guest_name or 'Booking Guest' in res.guest_name or 'Guest' in res.guest_name and len(res.guest_name) < 30:
                                        res.guest_name = earn.guest_name
                                        # also split for Questura if empty
                                        if not res.guest_first_name and ' ' in earn.guest_name:
                                            parts = earn.guest_name.split()
                                            res.guest_first_name = parts[0]
                                            res.guest_surname = ' '.join(parts[1:])
                                        changed = True
                                # Dates (authoritative from payout)
                                if earn.start_date and res.check_in != earn.start_date:
                                    res.check_in = earn.start_date
                                    changed = True
                                if earn.end_date and res.check_out != earn.end_date:
                                    res.check_out = earn.end_date
                                    changed = True
                                # Financials — total_price drives Dashboard revenue; use net (Amount+withholding = bank payout)
                                # Keep original total_price if already set and close to net (avoid overwriting manual edits)
                                if earn.net and (not res.total_price or abs(res.total_price - earn.net) > 1.0):
                                    res.total_price = round(earn.net, 2)
                                    res.amount_paid = round(earn.net, 2)
                                    res.payment_status = 'paid'
                                    changed = True
                                # N guests: arrivals .xls is authoritative (guest's booking) — overwrite when different
                                if is_res_report and entry.get('adults'):
                                    if res.num_adults != entry['adults'] or (res.num_guests or 0) != (entry.get('guests') or 0):
                                        res.num_adults = entry['adults']
                                        res.num_children = entry.get('children', 0) or 0
                                        res.num_guests = entry.get('guests') or res.num_guests
                                        changed = True
                                # N guests: CSV doesn't have it — keep existing, don't overwrite
                                if changed:
                                    # ensure external_uid is set for future exact matches
                                    if not res.external_uid:
                                        res.external_uid = code
                                    # mark confirmed so it counts in revenue
                                    if res.status == 'pending':
                                        res.status = 'confirmed'
                                    elif res.status == 'cancelled' and res.external_uid == code:
                                        # arrivals file says ok + exact code match → resurrect
                                        res.status = 'confirmed'
                        db.session.commit()
                        _stored_ok = sum(1 for e in result['per_code'] if not e.get('is_cancelled'))
                        _msg = f'Stored {_stored_ok} earnings ({stored_new} new) and auto-synced {synced_new} to reservations.'
                        if cancelled_marked or cancelled_earnings_deleted or cancelled_earnings_kept:
                            _msg += (
                                f' Cancelled: {cancelled_marked} reservations marked,'
                                f' {cancelled_earnings_deleted} estimated payouts removed,'
                                f' {cancelled_earnings_kept} real Finance payouts kept.'
                            )
                        flash(_msg, 'success')
                        # refresh stored
                        stored = Earning.query.order_by(Earning.payout_date.desc(), Earning.start_date.desc()).all()
                        # recompute stored totals after store
                        _gross = sum(e.gross_earnings for e in stored)
                        _amount = sum(e.amount for e in stored)
                        _service = sum(e.service_fee for e in stored)
                        _with = sum(e.withholding for e in stored)
                        _net = sum(e.net for e in stored)
                        _nights = sum(e.nights or 0 for e in stored)
                        stored_totals = dict(count=len(stored), gross=_gross, amount=_amount, service=_service, withholding=_with, net=_net, nights=_nights,
                                             avg_net_night=(_net/_nights if _nights else 0), avg_gross_night=(_gross/_nights if _nights else 0))
            except Exception as e:
                current_app.logger.exception('Earnings parse failed')
                error = f'Failed to parse file: {e}'

    return render_template('admin_earnings.html', result=result, error=error, sample=sample, stored=stored, stored_totals=stored_totals)


@bp.route('/admin/smart-access')
@login_required
def admin_smart_access() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    apartment = Apartment.query.first()
    if not apartment:
        apartment = Apartment(price_per_night=130.00)
        db.session.add(apartment)
        db.session.commit()

    gate_configured = bool(apartment.shelly_enabled)
    door_configured = bool(apartment.nuki_enabled)
    return render_template(
        'admin_smart_access.html',
        apartment=apartment,
        gate_configured=gate_configured,
        door_configured=door_configured,
    )


@bp.route('/admin/smart-access/preview')
@login_required
def admin_smart_access_preview() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    apartment = get_apartment()
    gate_configured = bool(apartment and apartment.shelly_enabled)
    door_configured = bool(apartment and apartment.nuki_enabled)
    show_door_button = door_configured and (apartment.nuki_show_door_button is not False)

    from app.services.wifi_qr import wifi_qr_data_uri

    wifi_qr = wifi_qr_data_uri(apartment)

    sample = Reservation(
        id=9999,
        guest_name='Sample Guest',
        check_in=date.today(),
        check_out=date.today() + timedelta(days=3),
        keypad_code='123456' if door_configured else None,
        checkin_token='preview',
        access_token='preview',
    )
    return render_template(
        'guest_access.html',
        reservation=sample,
        apartment=apartment,
        gate_configured=gate_configured,
        door_configured=door_configured,
        show_door_button=show_door_button,
        wifi_qr=wifi_qr,
        preview=True,
    )


# ── Boiler Shelly (hot water) manual controls ─────────────────────────────────

@bp.route('/admin/boiler/on', methods=['POST'])
@login_required
def admin_boiler_on() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.services.boiler import get_boiler_service
    svc = get_boiler_service(get_apartment())
    if not svc or not svc.is_configured():
        flash('Boiler Shelly not configured — enable it and set device ID 206ef104b850 in Trust Badges → Smart Access.', 'danger')
        return redirect(url_for('routes.admin_trust_badges'))
    try:
        svc.turn_on()
        admin_audit_log('boiler_on', 'Apartment', get_apartment().id)
        flash('Boiler turned ON (07:00 check-in job would also do this).', 'success')
    except Exception as e:
        flash(f'Boiler ON failed: {e}', 'danger')
    return redirect(url_for('routes.admin_trust_badges'))


@bp.route('/admin/boiler/off', methods=['POST'])
@login_required
def admin_boiler_off() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.services.boiler import get_boiler_service
    svc = get_boiler_service(get_apartment())
    if not svc or not svc.is_configured():
        flash('Boiler Shelly not configured.', 'danger')
        return redirect(url_for('routes.admin_trust_badges'))
    try:
        svc.turn_off()
        admin_audit_log('boiler_off', 'Apartment', get_apartment().id)
        flash('Boiler turned OFF (16:00 check-out job respects gap >=2).', 'success')
    except Exception as e:
        flash(f'Boiler OFF failed: {e}', 'danger')
    return redirect(url_for('routes.admin_trust_badges'))


@bp.route('/admin/boiler/status')
@login_required
def admin_boiler_status() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.services.boiler import get_boiler_service
    svc = get_boiler_service(get_apartment())
    if not svc or not svc.is_configured():
        return jsonify({'configured': False, 'error': 'Boiler not enabled/configured'})
    try:
        status = svc.get_status()
        return jsonify({'configured': True, 'status': status})
    except Exception as e:
        return jsonify({'configured': True, 'error': str(e)}), 500


@bp.route('/admin/boiler/test-jobs', methods=['POST'])
@login_required
def admin_boiler_test_jobs() -> Response | str:
    """Dry-run the 07:00/16:00 jobs for today — shows what would happen without toggling."""
    if not current_user.is_admin:
        abort(403)
    from datetime import date as _date

    from app.services.boiler import run_boiler_checkin_job, run_boiler_checkout_job, should_turn_off_on_checkout
    from app.models import Reservation

    today = _date.today()
    checkins = Reservation.query.filter(Reservation.status != 'cancelled', Reservation.check_in == today).count()
    checkouts = Reservation.query.filter(Reservation.status != 'cancelled', Reservation.check_out == today).count()
    nxt = None
    if checkouts:
        from app.services.boiler import _next_checkin_after
        nxt = _next_checkin_after(today)
        gap = (nxt - today).days if nxt else None
        would_off = all(should_turn_off_on_checkout(r.check_out) for r in Reservation.query.filter(Reservation.status != 'cancelled', Reservation.check_out == today).all())
    else:
        gap = None
        would_off = False
    # If ?do=1, actually run the jobs
    if request.args.get('do') == '1' or request.form.get('do') == '1':
        r1 = run_boiler_checkin_job(today)
        r2 = run_boiler_checkout_job(today)
        flash(f'Boiler jobs executed: check-in {r1} | check-out {r2}', 'info')
    else:
        flash(f'[DRY RUN {today}] check-ins={checkins} → would force ON at 07:00 | check-outs={checkouts} → would OFF={would_off} (next check-in {nxt}, gap {gap} days, OFF only if gap>=2)', 'info')
    return redirect(url_for('routes.admin_trust_badges'))


@bp.route('/admin/wifi', methods=['GET', 'POST'])
@login_required
def admin_wifi() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    apartment = Apartment.query.first()
    if not apartment:
        apartment = Apartment(name='Lotto 235 Garbatella', price_per_night=130.00)
        db.session.add(apartment)
        db.session.commit()

    if request.method == 'POST':
        apartment.wifi_ssid = request.form.get('wifi_ssid', '').strip()
        apartment.wifi_password = request.form.get('wifi_password', '').strip()
        apartment.wifi_security = request.form.get('wifi_security', 'WPA').strip().upper()
        apartment.wifi_band = request.form.get('wifi_band', '').strip()
        apartment.wifi_hidden = request.form.get('wifi_hidden') == '1'
        db.session.commit()
        admin_audit_log('update_wifi', 'Apartment', apartment.id, f"Wi-Fi '{apartment.wifi_ssid}' configured")
        flash(_('Guest Wi-Fi settings saved!'), 'success')
        return redirect(url_for('routes.admin_wifi'))

    from app.services.wifi_qr import wifi_qr_data_uri

    qr_data_uri = wifi_qr_data_uri(apartment)
    preview_data = {
        'ssid': apartment.wifi_ssid,
        'password': apartment.wifi_password,
        'security': apartment.wifi_security,
        'band': apartment.wifi_band,
        'hidden': apartment.wifi_hidden,
    }
    return render_template('admin_wifi.html', apartment=apartment, qr_data_uri=qr_data_uri, preview_data=preview_data)


@bp.route('/admin/wifi/qr.png')
@login_required
def admin_wifi_qr_png() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    apartment = Apartment.query.first()
    scale = request.args.get('scale', 10, type=int) or 10

    from app.services.wifi_qr import wifi_qr_bytes

    png = wifi_qr_bytes(apartment, scale=scale)
    if not png:
        abort(404)

    return Response(
        png,
        mimetype='image/png',
        headers={'Content-Disposition': 'attachment; filename="lotto235-wifi-qr.png"'},
    )


@bp.route('/admin/wifi/print')
@login_required
def admin_wifi_print() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    apartment = Apartment.query.first()

    from app.services.wifi_qr import wifi_qr_data_uri

    qr_data_uri = wifi_qr_data_uri(apartment)
    if not qr_data_uri:
        flash(_('Configure the guest Wi-Fi before printing.'), 'warning')
        return redirect(url_for('routes.admin_wifi'))

    return render_template('admin_wifi_print.html', apartment=apartment, qr_data_uri=qr_data_uri)


@bp.route('/admin/trust-badges', methods=['GET', 'POST'])
@login_required
def admin_trust_badges() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    apartment = Apartment.query.first()
    if not apartment:
        apartment = Apartment(price_per_night=130.00)
        db.session.add(apartment)
        db.session.commit()

    if request.method == 'POST':
        apartment.booking_property_id = request.form.get('booking_property_id', '').strip() or None
        apartment.airbnb_listing_id = request.form.get('airbnb_listing_id', '').strip() or None
        apartment.google_place_id = request.form.get('google_place_id', '').strip() or None
        apartment.tripadvisor_location_id = request.form.get('tripadvisor_location_id', '').strip() or None
        apartment.vrbo_listing_id = request.form.get('vrbo_listing_id', '').strip() or None

        for i in [1, 2, 3]:
            setattr(
                apartment, f'custom_badge_{i}_image', request.form.get(f'custom_badge_{i}_image', '').strip() or None
            )
            setattr(apartment, f'custom_badge_{i}_link', request.form.get(f'custom_badge_{i}_link', '').strip() or None)
            setattr(apartment, f'custom_badge_{i}_alt', request.form.get(f'custom_badge_{i}_alt', '').strip() or None)

        apartment.show_reviews_in_footer = bool(request.form.get('show_reviews_in_footer'))
        apartment.show_reviews_on_homepage = bool(request.form.get('show_reviews_on_homepage'))
        apartment.show_reviews_on_booking = bool(request.form.get('show_reviews_on_booking'))
        apartment.show_payment_badges_in_footer = bool(request.form.get('show_payment_badges_in_footer'))
        apartment.show_payment_badges_on_checkout = bool(request.form.get('show_payment_badges_on_checkout'))

        apartment.booking_widget_js = request.form.get('booking_widget_js', '').strip() or None
        apartment.airbnb_widget_js = request.form.get('airbnb_widget_js', '').strip() or None
        apartment.google_widget_js = request.form.get('google_widget_js', '').strip() or None
        apartment.trustpilot_widget_js = request.form.get('trustpilot_widget_js', '').strip() or None

        apartment.shelly_enabled = bool(request.form.get('shelly_enabled'))
        apartment.shelly_host = request.form.get('shelly_host', '').strip() or None
        apartment.shelly_relay_channel = request.form.get('shelly_relay_channel', type=int) or 0

        # Boiler Shelly (hot water)
        apartment.boiler_shelly_enabled = bool(request.form.get('boiler_shelly_enabled'))
        apartment.boiler_shelly_device_id = request.form.get('boiler_shelly_device_id', '').strip() or None
        apartment.boiler_shelly_channel = request.form.get('boiler_shelly_channel', type=int) or 0
        # optional host fallback for boiler (local mode)
        if request.form.get('boiler_shelly_host') is not None:
            apartment.boiler_shelly_host = request.form.get('boiler_shelly_host', '').strip() or None

        apartment.nuki_enabled = bool(request.form.get('nuki_enabled'))
        apartment.nuki_show_door_button = 'nuki_show_door_button' in request.form
        apartment.nuki_smartlock_id = request.form.get('nuki_smartlock_id', '').strip() or None
        apartment.nuki_web_token = request.form.get('nuki_web_token', '').strip() or None
        apartment.nuki_web_base_url = request.form.get('nuki_web_base_url', '').strip() or 'https://api.nuki.io'
        apartment.nuki_unlock_action = request.form.get('nuki_unlock_action', 'unlock')

        apartment.whatsapp_number = request.form.get('whatsapp_number', '').strip() or None
        apartment.whatsapp_default_message = request.form.get('whatsapp_default_message', '').strip() or None

        db.session.commit()
        admin_audit_log('update_trust_badges', 'Apartment', apartment.id)
        flash(_('Trust Badges & Widgets settings saved!'), 'success')
        return redirect(url_for('routes.admin_trust_badges'))

    return render_template('admin_trust_badges.html', apartment=apartment)


# ── Coupons ──────────────────────────────────────────────────────────────────


@bp.route('/admin/coupons/create', methods=['POST'])
@login_required
def admin_create_coupon() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    code = request.form.get('coupon_code', '').strip().upper()
    discount_type = request.form.get('discount_type', 'percentage')
    try:
        discount_value = float(request.form.get('discount_value', 0))
    except ValueError:
        flash('Discount value must be a valid number.', 'danger')
        return redirect(url_for('routes.admin_pricing'))

    if not code:
        flash('Voucher string code field cannot be empty.', 'danger')
        return redirect(url_for('routes.admin_pricing'))

    existing = Coupon.query.filter_by(code=code).first()
    if existing:
        flash('A coupon voucher with this exact string code already exists!', 'warning')
        return redirect(url_for('routes.admin_pricing'))

    new_coupon = Coupon(code=code, discount_type=discount_type, discount_value=discount_value, active=True)
    db.session.add(new_coupon)
    db.session.commit()

    flash(f'Promotional code "{code}" has been published successfully!', 'success')
    return redirect(url_for('routes.admin_pricing'))


@bp.route('/admin/coupons/<int:coupon_id>/delete', methods=['POST'])
@login_required
def admin_delete_coupon(coupon_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    coupon = Coupon.query.get_or_404(coupon_id)
    db.session.delete(coupon)
    db.session.commit()
    flash('Voucher deleted.', 'success')
    return redirect(url_for('routes.admin_pricing'))


# ── Reservations ─────────────────────────────────────────────────────────────


@bp.route('/admin/reservations/<int:res_id>/confirm', methods=['POST'])
@login_required
def admin_confirm_reservation(res_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(res_id)
    res.status = 'confirmed'
    db.session.commit()
    admin_audit_log('confirm_reservation', 'Reservation', res_id)
    flash(f'Reservation #{res_id} confirmed.', 'success')
    return redirect(url_for('routes.admin_dashboard'))


@bp.route('/admin/reservations/<int:res_id>/cancel', methods=['POST'])
@login_required
def admin_cancel_reservation(res_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(res_id)
    from app.services.smart_lock import revoke_reservation_keypad

    revoke_reservation_keypad(res)
    res.status = 'cancelled'
    db.session.commit()
    admin_audit_log('cancel_reservation', 'Reservation', res_id, 'Cancelled by admin')
    flash(f'Reservation #{res_id} cancelled.', 'info')
    return redirect(url_for('routes.admin_dashboard'))


@bp.route('/admin/cancel-booking/<token>', methods=['GET'])
@login_required
def admin_cancel_via_token(token: str) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    reservation = Reservation.query.filter_by(cancel_token=token).first_or_404()
    from app.services.smart_lock import revoke_reservation_keypad

    revoke_reservation_keypad(reservation)
    reservation.status = 'cancelled'
    db.session.commit()
    flash('Booking cancelled (admin).', 'success')
    return redirect(url_for('routes.admin_dashboard'))


def _is_external_reservation(res: Reservation) -> bool:
    return res.source not in ('direct', 'stripe')


@bp.route('/admin/reservations/<int:res_id>/edit', methods=['POST'])
@login_required
def admin_edit_reservation(res_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(res_id)
    if not _is_external_reservation(res):
        flash('Only external (Airbnb/Booking/VRBO) reservations can be edited here.', 'warning')
        return redirect(url_for('routes.admin_dashboard'))

    try:
        check_in = date.fromisoformat(request.form.get('check_in', ''))
        check_out = date.fromisoformat(request.form.get('check_out', ''))
    except ValueError:
        flash('Invalid dates.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))

    num_guests = request.form.get('num_guests', type=int) or res.num_guests

    if check_out <= check_in:
        flash('Check-out must be after check-in.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))
    if (check_out - check_in).days > 28:
        flash('You can book a maximum of 28 nights.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))
    if not (1 <= num_guests <= 4):
        flash('Guests must be between 1 and 4.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))

    conflicts = Reservation.query.filter(
        Reservation.status != 'cancelled',
        Reservation.id != res_id,
        Reservation.check_in < check_out,
        Reservation.check_out > check_in,
    ).count()
    if conflicts:
        flash('Those dates overlap another reservation.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))

    res.check_in = check_in
    res.check_out = check_out
    res.num_guests = num_guests
    res.num_adults = num_guests
    res.num_children = 0
    db.session.commit()
    admin_audit_log('edit_reservation', 'Reservation', res_id, f'{res.source} {check_in} → {check_out}')
    flash(f'Reservation #{res_id} updated.', 'success')
    return redirect(url_for('routes.admin_dashboard'))


@bp.route('/admin/reservations/<int:res_id>/finance', methods=['POST'])
@login_required
def admin_update_finance(res_id: int) -> Response | str:
    """Edit revenue (total_price) and paid status for any reservation.

    Accessible from Dashboard and History tables. Updates total_price,
    payment_status and keeps amount_paid in sync.
    """
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(res_id)
    raw_price = request.form.get('total_price', '').strip()
    raw_status = request.form.get('payment_status', '').strip()
    raw_amount_paid = request.form.get('amount_paid', '').strip()

    # ── total_price ───────────────────────────────────────────────────
    if raw_price != '':
        try:
            new_price = round(float(raw_price), 2)
            if new_price < 0:
                raise ValueError()
        except ValueError:
            flash('Invalid revenue amount.', 'danger')
            return redirect(request.referrer or url_for('routes.admin_dashboard'))
        old_price = res.total_price
        res.total_price = new_price
    else:
        old_price = res.total_price

    # ── amount_paid (optional override) ───────────────────────────────
    amount_paid_explicit = False
    if raw_amount_paid != '':
        try:
            new_paid = round(float(raw_amount_paid), 2)
            if new_paid < 0:
                raise ValueError()
            res.amount_paid = new_paid
            amount_paid_explicit = True
        except ValueError:
            flash('Invalid amount paid.', 'danger')
            return redirect(request.referrer or url_for('routes.admin_dashboard'))

    # ── payment_status ────────────────────────────────────────────────
    allowed = {'unpaid', 'paid', 'deposit_paid', 'refunded'}
    if raw_status:
        if raw_status not in allowed:
            flash('Invalid payment status.', 'danger')
            return redirect(request.referrer or url_for('routes.admin_dashboard'))
        res.payment_status = raw_status
        # Auto-sync amount_paid ↔ total_price when not explicitly set
        if not amount_paid_explicit:
            if raw_status == 'paid':
                res.amount_paid = res.total_price
                if res.status == 'pending':
                    res.status = 'confirmed'
            elif raw_status == 'unpaid':
                res.amount_paid = 0.0
            elif raw_status == 'deposit_paid' and not res.amount_paid:
                res.amount_paid = round(res.total_price * 0.3, 2)
            elif raw_status == 'refunded':
                # keep amount_paid as is for refund record
                pass

    # Guard: amount_paid should not exceed total_price unless refunded
    if res.payment_status != 'refunded' and res.amount_paid and res.amount_paid > res.total_price:
        res.amount_paid = res.total_price

    db.session.commit()
    admin_audit_log(
        'update_finance', 'Reservation', res_id,
        f'price {old_price} → {res.total_price}, status {raw_status or res.payment_status}, paid {res.amount_paid}',
    )
    flash(f'Reservation #{res_id} — revenue €{res.total_price:.2f} / {res.payment_status} saved.', 'success')
    return redirect(request.referrer or url_for('routes.admin_dashboard'))


@bp.route('/admin/reservations/<int:res_id>/delete', methods=['POST'])
@login_required
def admin_delete_reservation(res_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(res_id)
    # Hard delete is only for external (OTA) reservations — direct bookings
    # should be cancelled (refund flow) to preserve revenue/compliance history.
    if not _is_external_reservation(res):
        flash('Direct bookings cannot be hard-deleted. Use Cancel to refund and archive — they will appear in History.', 'warning')
        return redirect(url_for('routes.admin_dashboard'))

    from app.models import QuesturaLog, Ross1000Log

    QuesturaLog.query.filter_by(reservation_id=res_id).delete()
    Ross1000Log.query.filter_by(reservation_id=res_id).delete()
    db.session.delete(res)
    db.session.commit()
    admin_audit_log('delete_reservation', 'Reservation', res_id, f'Deleted {res.source} reservation')
    flash(f'Reservation #{res_id} deleted.', 'success')
    return redirect(url_for('routes.admin_dashboard'))


@bp.route('/admin/reservations/bulk-delete', methods=['POST'])
@login_required
def admin_bulk_delete_reservations() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    from app.models import QuesturaLog, Ross1000Log

    selected_ids = request.form.getlist('reservation_ids', type=int)
    if not selected_ids:
        flash('No reservations selected.', 'warning')
        return redirect(url_for('routes.admin_dashboard'))

    reservations = Reservation.query.filter(Reservation.id.in_(selected_ids)).all()

    deleted = 0
    skipped_direct = 0
    for res in reservations:
        if not _is_external_reservation(res):
            skipped_direct += 1
            continue
        QuesturaLog.query.filter_by(reservation_id=res.id).delete()
        Ross1000Log.query.filter_by(reservation_id=res.id).delete()
        db.session.delete(res)
        deleted += 1

    db.session.commit()
    if deleted:
        admin_audit_log('bulk_delete_reservations', 'Reservation', None, f'Deleted {deleted} reservations')
        msg = f'{deleted} reservation(s) deleted.'
        if skipped_direct:
            msg += f' {skipped_direct} direct booking(s) skipped (use Cancel).'
        flash(msg, 'success' if not skipped_direct else 'warning')
    else:
        flash('No external reservations selected — direct bookings cannot be hard-deleted (use Cancel).', 'warning')
    return redirect(url_for('routes.admin_dashboard'))


# ── Feeds ────────────────────────────────────────────────────────────────────


@bp.route('/admin/feeds/add', methods=['GET', 'POST'])
@login_required
def add_feed() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    form = ICalFeedForm()
    if form.validate_on_submit():
        feed = ICalFeed(
            name=form.name.data, ical_url=form.ical_url.data, platform=form.platform.data, active=form.active.data
        )
        db.session.add(feed)
        db.session.commit()
        flash('iCal feed added.', 'success')
        return redirect(url_for('routes.admin_dashboard'))

    return render_template('admin_feed_form.html', form=form, edit=False)


@bp.route('/admin/feeds/<int:feed_id>/edit', methods=['GET', 'POST'])
@login_required
def edit_feed(feed_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    feed = ICalFeed.query.get_or_404(feed_id)
    form = ICalFeedForm(obj=feed)
    if form.validate_on_submit():
        form.populate_obj(feed)
        db.session.commit()
        flash('iCal feed updated.', 'success')
        return redirect(url_for('routes.admin_dashboard'))

    return render_template('admin_feed_form.html', form=form, edit=True, feed=feed)


@bp.route('/admin/feeds/<int:feed_id>/delete', methods=['POST'])
@login_required
def delete_feed(feed_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    feed = ICalFeed.query.get_or_404(feed_id)
    db.session.delete(feed)
    db.session.commit()
    flash('iCal feed deleted.', 'success')
    return redirect(url_for('routes.admin_dashboard'))


@bp.route('/admin/feeds/sync', methods=['POST'])
@login_required
def sync_feeds_now() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    from app.services.ical_sync import sync_all_feeds

    added, cancelled, errors = sync_all_feeds()
    flash(f'Sync complete: {added} added, {cancelled} cancelled, {errors} errors.', 'info')
    return redirect(url_for('routes.admin_dashboard'))


# ── Testimonials ─────────────────────────────────────────────────────────────


@bp.route('/admin/testimonials')
@login_required
def admin_testimonials() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    testimonials = Testimonial.query.order_by(Testimonial.created_at.desc()).all()
    stats = {
        'testimonials_total': Testimonial.query.count(),
        'testimonials_published': Testimonial.query.filter_by(is_published=True).count(),
        'testimonials_pending': Testimonial.query.filter_by(is_published=False).count(),
        'testimonials_featured': Testimonial.query.filter_by(is_featured=True).count(),
    }
    return render_template('admin_testimonials.html', testimonials=testimonials, stats=stats)


@bp.route('/admin/testimonials/<int:testimonial_id>/publish', methods=['POST'])
@login_required
def admin_toggle_testimonial_publish(testimonial_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    t = Testimonial.query.get_or_404(testimonial_id)
    t.is_published = not t.is_published
    db.session.commit()
    flash('Testimonial updated.', 'success')
    return redirect(url_for('routes.admin_testimonials'))


@bp.route('/admin/testimonials/<int:testimonial_id>/feature', methods=['POST'])
@login_required
def admin_toggle_testimonial_feature(testimonial_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    t = Testimonial.query.get_or_404(testimonial_id)
    t.is_featured = not t.is_featured
    db.session.commit()
    flash('Testimonial featured status updated.', 'success')
    return redirect(url_for('routes.admin_testimonials'))


@bp.route('/admin/testimonials/<int:testimonial_id>/delete', methods=['POST'])
@login_required
def admin_delete_testimonial(testimonial_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    t = Testimonial.query.get_or_404(testimonial_id)
    db.session.delete(t)
    db.session.commit()
    flash('Testimonial deleted.', 'success')
    return redirect(url_for('routes.admin_testimonials'))


# ── Access Management ────────────────────────────────────────────────────────


@bp.route('/admin/access/generate-link', methods=['POST'])
@login_required
def admin_generate_access_link() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    res_id = request.form.get('reservation_id', type=int)
    res = Reservation.query.get_or_404(res_id)

    res.access_token = secrets.token_urlsafe(32)
    res.access_token_created = datetime.utcnow()
    db.session.commit()

    access_url = url_for('routes.guest_access', token=res.access_token, _external=True)
    flash(f'Access link generated: {access_url}', 'success')
    return redirect(url_for('routes.admin_dashboard'))


@bp.route('/admin/access/send-link', methods=['POST'])
@login_required
def admin_send_access_link() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    res_id = request.form.get('reservation_id', type=int)
    res = Reservation.query.get_or_404(res_id)

    if not res.access_token:
        res.access_token = secrets.token_urlsafe(32)
        res.access_token_created = datetime.utcnow()
        db.session.commit()

    access_url = url_for('routes.guest_access', token=res.access_token, _external=True)
    checkin_url = (
        url_for('routes.guest_self_checkin', token=res.checkin_token, _external=True) if res.checkin_token else '#'
    )

    subject = f"Accesso all'appartamento \u2014 {res.guest_name}"
    html = render_template('email_access_link.html', reservation=res, access_url=access_url, checkin_url=checkin_url)

    if current_app.config.get('MAIL_SUPPRESS_SEND') or current_app.config.get('TESTING'):
        current_app.logger.info('Email suppressed (TESTING): access link for #%s', res.id)
        flash('Email suppressed (test mode) — not sent.', 'info')
        return redirect(url_for('routes.admin_dashboard'))

    try:
        from app.services.email_service import send_email

        ok = send_email([res.guest_email], subject, html)
        if ok:
            flash('Access link sent by email.', 'success')
        else:
            flash('Email delivery failed (check BREVO_API_KEY) — copy the access link from the guest page instead.', 'warning')
    except Exception as e:
        current_app.logger.error('Access link email failed: %s', e)
        flash(f'Error sending email: {e}', 'danger')

    return redirect(url_for('routes.admin_dashboard'))


@bp.route('/admin/access/regenerate-token', methods=['POST'])
@login_required
def admin_regenerate_access_token() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    res_id = request.form.get('reservation_id', type=int)
    res = Reservation.query.get_or_404(res_id)
    res.access_token = secrets.token_urlsafe(32)
    res.access_token_created = datetime.utcnow()
    db.session.commit()
    flash('Access token regenerated.', 'success')
    return redirect(url_for('routes.admin_dashboard'))


def _rome_zone():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo('Europe/Rome')
    except Exception:
        from datetime import timedelta, timezone

        m = date.today().month
        return timezone(timedelta(hours=2 if 3 <= m <= 10 else 1))


def access_window_utc(reservation):
    """Return (start, end) UTC datetimes for the smart access window.

    Delegates to Reservation.get_access_window_utc() so custom HH:MM overrides
    are respected (default 13:00→13:00). Keeps legacy fallback for old DB rows.
    """
    if hasattr(reservation, 'get_access_window_utc'):
        try:
            return reservation.get_access_window_utc()
        except Exception:
            pass
    from datetime import datetime as _dt

    tz = _rome_zone()
    start = _dt(reservation.check_in.year, reservation.check_in.month, reservation.check_in.day, 13, 0, tzinfo=tz)
    end = _dt(reservation.check_out.year, reservation.check_out.month, reservation.check_out.day, 13, 0, tzinfo=tz)
    return start.astimezone(UTC), end.astimezone(UTC)


@bp.route('/admin/access/generate-keypad-code', methods=['POST'])
@login_required
def admin_generate_keypad_code() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    res = Reservation.query.get_or_404(request.form.get('reservation_id', type=int))

    from app.services.smart_lock import SmartLockError, get_nuki_service

    apt = get_apartment()
    if not apt:
        flash('No apartment configured.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))

    svc = get_nuki_service(apt)
    if not svc.is_configured():
        flash('Nuki door not configured. Set NUKI_SMARTLOCK_ID / NUKI_WEB_TOKEN or the Smart Access page.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))

    back = request.referrer or url_for('routes.admin_dashboard')
    try:
        start_utc, end_utc = access_window_utc(res)
        name = f'Res{res.id} {res.guest_name}'.strip()[:20]
        # Manual code path: admin typed a specific 6-digit PIN (e.g. to
        # restore a code that was already sent to the guest before a revoke).
        custom_code = (request.form.get('custom_code') or '').strip()
        if custom_code:
            if not (custom_code.isdigit() and len(custom_code) == 6):
                flash('Custom code must be exactly 6 digits.', 'danger')
                return redirect(back)
            if custom_code.startswith('12'):
                flash('Code cannot start with “12” (reserved by Nuki).', 'danger')
                return redirect(back)
            try:
                existing = {
                    str(a.get('code'))
                    for a in svc._get_auths()
                    if a.get('type') == 13 and a.get('code')
                }
                if custom_code in existing and custom_code != (res.keypad_code or ''):
                    flash(f'Code {custom_code} is already in use on the Nuki device. Choose another.', 'danger')
                    return redirect(back)
            except SmartLockError:
                pass  # non-fatal — let the PUT decide
            if res.keypad_auth_id:
                try:
                    svc.revoke_keypad_code(res.keypad_auth_id)
                except SmartLockError:
                    pass
                import time as _time

                _time.sleep(1)
            import requests

            payload = {
                'name': name,
                'type': 13,
                'code': int(custom_code),
                'smartlockIds': [int(apt.nuki_smartlock_id)],
                'allowedFromDate': start_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                'allowedUntilDate': end_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                'allowedWeekDays': 127,
                'allowedFromTime': 0,
                'allowedUntilTime': 0,
            }
            try:
                resp = requests.put(f'{svc.base_url}/smartlock/auth', headers=svc._get_headers(), json=payload, timeout=15)
                resp.raise_for_status()
            except Exception as e:
                current_app.logger.warning('Custom-code create failed for res #%s code %s: %s', res.id, custom_code, e)
                flash(f'Failed to set custom code {custom_code} on Nuki: {e}', 'danger')
                return redirect(back)
            res.keypad_code = custom_code
            res.keypad_created_at = datetime.utcnow()
            res.keypad_auth_id = svc.find_keypad_auth_id(custom_code)
            db.session.commit()
            window_str = res.access_window_display() if hasattr(res, 'access_window_display') else f"13:00 {res.check_in.strftime('%d/%m/%Y')} → 13:00 {res.check_out.strftime('%d/%m/%Y')} (Rome)"
            flash(f'Keypad code {custom_code} set for {res.guest_name}. Valid {window_str}.', 'success')
            if not res.keypad_auth_id:
                flash('Note: the code was accepted but not yet confirmed on the Nuki device. It will be revocable once it syncs.', 'warning')
            return redirect(back)
        # If a code already exists, try to keep same PIN on regenerate
        old_code = (res.keypad_code or '').strip()
        if old_code and old_code.isdigit() and len(old_code) == 6:
            try:
                svc.revoke_keypad_code(res.keypad_auth_id)
            except SmartLockError:
                pass
            import time as _time
            _time.sleep(1)
            # Try to recreate with same number and new window
            import requests
            payload = {
                'name': name,
                'type': 13,
                'code': int(old_code),
                'smartlockIds': [int(apt.nuki_smartlock_id)],
                'allowedFromDate': start_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                'allowedUntilDate': end_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                'allowedWeekDays': 127,
                'allowedFromTime': 0,
                'allowedUntilTime': 0,
            }
            try:
                resp = requests.put(f'{svc.base_url}/smartlock/auth', headers=svc._get_headers(), json=payload, timeout=15)
                resp.raise_for_status()
                res.keypad_code = old_code
                res.keypad_created_at = datetime.utcnow()
                res.keypad_auth_id = svc.find_keypad_auth_id(old_code)
                db.session.commit()
                window_str = res.access_window_display() if hasattr(res, 'access_window_display') else f"13:00 {res.check_in.strftime('%d/%m/%Y')} → 13:00 {res.check_out.strftime('%d/%m/%Y')} (Rome)"
                flash(f'Keypad code {old_code} re-created for {res.guest_name} (same PIN). Valid {window_str}.', 'success')
                if not res.keypad_auth_id:
                    flash('Note: the code was accepted but not yet confirmed on the Nuki device. It will be revocable once it syncs.', 'warning')
                return redirect(back)
            except Exception as e:
                current_app.logger.warning('Same-code recreate failed for res #%s code %s: %s — falling back to new code', res.id, old_code, e)
                # fall through to generate new code
        # No old code or same-code path failed — generate fresh
        if res.keypad_auth_id:
            try:
                svc.revoke_keypad_code(res.keypad_auth_id)
            except SmartLockError:
                pass
        code = svc.create_keypad_code(name, start_utc, end_utc)
        res.keypad_code = code
        res.keypad_created_at = datetime.utcnow()
        res.keypad_auth_id = svc.find_keypad_auth_id(code)
        db.session.commit()
        window_str = res.access_window_display() if hasattr(res, 'access_window_display') else f"13:00 {res.check_in.strftime('%d/%m/%Y')} → 13:00 {res.check_out.strftime('%d/%m/%Y')} (Rome)"
        flash(
            f'Keypad code {code} created for {res.guest_name}. '
            f'Valid {window_str}.',
            'success',
        )
        if not res.keypad_auth_id:
            flash('Note: the code was accepted but not yet confirmed on the Nuki device. It will be revocable once it syncs.', 'warning')
    except SmartLockError as e:
        flash(f'Failed to create keypad code: {e}', 'danger')

    return redirect(back)


@bp.route('/admin/access/revoke-keypad-code', methods=['POST'])
@login_required
def admin_revoke_keypad_code() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    res = Reservation.query.get_or_404(request.form.get('reservation_id', type=int))

    from app.services.smart_lock import SmartLockError, get_nuki_service

    apt = get_apartment()
    if not apt:
        flash('No apartment configured.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))

    auth_id = res.keypad_auth_id
    if auth_id:
        try:
            svc = get_nuki_service(apt)
            svc.revoke_keypad_code(auth_id)
        except SmartLockError as e:
            flash(f'Failed to revoke keypad code on Nuki: {e}', 'danger')

    res.keypad_code = None
    res.keypad_auth_id = None
    res.keypad_created_at = None
    db.session.commit()
    flash(f'Keypad code revoked for {res.guest_name}.', 'success')
    return redirect(request.referrer or url_for('routes.admin_dashboard'))


# ── Smart Lock Tests ────────────────────────────────────────────────────────


@bp.route('/admin/smart-access/test-gate', methods=['POST'])
@login_required
def admin_test_gate() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.services.smart_lock import SmartLockError, trigger_gate_open

    apartment = get_apartment()
    if not apartment:
        return jsonify({'success': False, 'error': 'No apartment configured.'}), 400
    try:
        ok, msg = trigger_gate_open(apartment)
    except SmartLockError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    return jsonify({'success': ok, 'message': msg if ok else 'Failed to open gate'})


@bp.route('/admin/smart-access/test-door', methods=['POST'])
@login_required
def admin_test_door() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.services.smart_lock import SmartLockError, trigger_door_unlock

    apartment = get_apartment()
    if not apartment:
        return jsonify({'success': False, 'error': 'No apartment configured.'}), 400
    try:
        ok, msg = trigger_door_unlock(apartment)
    except SmartLockError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    return jsonify({'success': ok, 'message': msg if ok else 'Failed to unlock door'})


# ── Bulk Operations ───────────────────────────────────────────────────────────


@bp.route('/admin/bulk-pricing', methods=['POST'])
@login_required
def admin_bulk_pricing() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    apartment = get_apartment()
    price = request.form.get('bulk_price', type=float)
    if price and price > 0:
        apartment.price_per_night = price
        db.session.commit()
        admin_audit_log('bulk_update_price', 'Apartment', apartment.id, f'Bulk price set to \u20ac{price}')
        flash(f'Price updated to \u20ac{price:.2f} for all dates.', 'success')
    else:
        flash('Invalid price.', 'danger')
    return redirect(url_for('routes.admin_pricing'))


# ── Automated Review Requests ────────────────────────────────────────────────


@bp.route('/admin/send-review-request/<int:reservation_id>', methods=['POST'])
@login_required
def admin_send_review_request(reservation_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    res = Reservation.query.get_or_404(reservation_id)
    if not res.guest_email:
        flash('No email on file for this reservation.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))
    try:
        sender_email = 'lotto235roma@gmail.com'
        review_url = url_for('routes.submit_testimonial', _external=True)
        payload = {
            'sender': {'name': 'Lotto235 Garbatella', 'email': sender_email},
            'to': [{'email': res.guest_email}],
            'subject': 'How was your stay? Leave a review!',
            'htmlContent': render_template('email_review_request.html', reservation=res, review_url=review_url),
        }
        from app.routes.helpers import _send_brevo_email

        r = _send_brevo_email(payload)
        if r.status_code in [200, 201, 202]:
            admin_audit_log('send_review_request', 'Reservation', res.id, f'Review request sent to {res.guest_email}')
            push_notification('Review request sent', f'Sent to {res.guest_name} ({res.guest_email})', 'info')
            flash('Review request sent.', 'success')
        else:
            flash('Failed to send review request.', 'danger')
    except Exception as e:
        flash(f'Error: {e}', 'danger')
    return redirect(url_for('routes.admin_dashboard'))


@bp.route('/admin/send-review-requests-bulk', methods=['POST'])
@login_required
def admin_send_review_requests_bulk() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    today = date.today()
    recent = Reservation.query.filter(
        Reservation.status == 'confirmed',
        Reservation.check_out <= today,
        Reservation.check_out >= today - timedelta(days=30),
        Reservation.guest_email.isnot(None),
    ).all()
    sent = 0
    for res in recent:
        try:
            review_url = url_for('routes.submit_testimonial', _external=True)
            payload = {
                'sender': {'name': 'Lotto235 Garbatella', 'email': 'lotto235roma@gmail.com'},
                'to': [{'email': res.guest_email}],
                'subject': 'How was your stay? Leave a review!',
                'htmlContent': render_template('email_review_request.html', reservation=res, review_url=review_url),
            }
            from app.routes.helpers import _send_brevo_email

            r = _send_brevo_email(payload)
            if r.status_code in [200, 201, 202]:
                sent += 1
        except Exception:
            pass
    flash(f'Review requests sent to {sent} guests.', 'success')
    return redirect(url_for('routes.admin_dashboard'))


# ── Guest Communication ──────────────────────────────────────────────────────


@bp.route('/admin/communication/guest-message/<int:reservation_id>')
@login_required
def admin_guest_message(reservation_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(reservation_id)
    apt = Apartment.query.first()

    if not res.checkin_token:
        res.checkin_token = secrets.token_urlsafe(32)
    if not res.access_token:
        res.access_token = secrets.token_urlsafe(32)
    db.session.commit()

    # Auto-generate a Nuki keypad code for the guest's stay window when
    # opening the guest-message page, if one doesn't exist yet.
    keypad_status = 'existing' if res.keypad_code else 'skipped'
    if not res.keypad_code:
        from app.services.smart_lock import SmartLockError, get_nuki_service

        try:
            svc = get_nuki_service(apt) if apt else None
            if svc and svc.is_configured():
                start_utc, end_utc = access_window_utc(res)
                name = f'Res{res.id} {res.guest_name}'.strip()[:20]
                code = svc.create_keypad_code(name, start_utc, end_utc)
                res.keypad_code = code
                res.keypad_created_at = datetime.utcnow()
                res.keypad_auth_id = svc.find_keypad_auth_id(code)
                db.session.commit()
                keypad_status = 'created'
                if not res.keypad_auth_id:
                    keypad_status = 'created_pending_auth'
            else:
                keypad_status = 'not_configured'
        except SmartLockError as e:
            keypad_status = f'error: {e}'
    checkin_url = url_for('routes.guest_self_checkin', token=res.checkin_token, _external=True)
    access_url = url_for('routes.guest_access', token=res.access_token, _external=True)
    guide_url = url_for('routes.guest_checkin_guide', token=res.access_token, _external=True)

    apt_name = apt.name if apt else 'Lotto 235 Garbatella'
    keypad_block = f"\n\U0001f511 *Codice di accesso keypad*: {res.keypad_code}\n" if res.keypad_code else ""
    guide_block = f"\n\U0001f5fa *Come raggiungere l'appartamento* — guida al self check-in:\n{guide_url}\n"
    guide_block_en = f"\n\U0001f5fa *Self Check-in Guide* (how to reach the apartment):\n{guide_url}\n"

    from app.services.tourist_tax import TouristTaxService

    tax_service = TouristTaxService(apt)
    tax_amount = tax_service.calculate_tax(res) if apt else 0.0
    tax_link = url_for('routes.guest_tax_link', token=res.checkin_token, _external=True)
    stay_pay_url = url_for('routes.guest_pay_stay', token=res.checkin_token, _external=True)
    stay_payment = get_stay_payment_breakdown(res, apt)
    city_tax_enabled = bool(res.guest_city_tax_enabled)
    if city_tax_enabled and tax_amount > 0 and not res.tourist_tax_paid:
        tax_block = f"""
\U0001f4b3 *Tassa di soggiorno* (€{tax_amount:.2f}) — pagala online:
{tax_link}"""
        tax_block_en = f"""
\U0001f4b3 *City Tax* (€{tax_amount:.2f}) — pay it online:
{tax_link}"""
    else:
        tax_block = ""
        tax_block_en = ""

    # Greeting label: if the guest name has been edited to a real name, use it;
    # otherwise fall back to the platform code embedded in the auto-generated
    # dashboard name (e.g. "Airbnb Guest (HMB4R8NMCZ)" → "HMB4R8NMCZ").
    import re as _re

    _name = (res.guest_name or '').strip()
    _auto = _re.fullmatch(r'(?:Airbnb|Booking|VRBO) Guest \(([^)]+)\)', _name)
    if _auto:
        guest_label = _auto.group(1)
    elif _name:
        guest_label = _name
    else:
        guest_label = res.external_uid or f'#{res.id}'

    checkin_message = f"""Ciao {guest_label},\n\nGrazie per aver prenotato presso {apt_name}!\n\nPer completare il check-in online (obbligatorio per legge italiana), clicca qui:\n{checkin_url}\n\nIl link \u00e8 valido dal {res.check_in.strftime('%d/%m/%Y')} al {res.check_out.strftime('%d/%m/%Y')}.\n\nDurante il soggiorno potrai aprire il cancello e la porta dell'appartamento da questo link:\n{access_url}{keypad_block}{tax_block}{guide_block}\n\nA presto!\n{apt_name}"""

    whatsapp_message = f"""Ciao {guest_label}! \U0001f44b\n\nGrazie per aver prenotato da {apt_name}!\n\n\U0001f511 *Check-in online (obbligatorio)*:\n{checkin_url}\n\n\U0001f6aa *Apri cancello e porta* (valido durante il soggiorno):\n{access_url}{keypad_block}{tax_block}\n\n\U0001f5fa *Come raggiungere l'appartamento* — guida al self check-in:\n{guide_url}\n\nDisponibile dal {res.check_in.strftime('%d/%m/%Y')} al {res.check_out.strftime('%d/%m/%Y')}.\n\nA presto!"""

    airbnb_message = f"""Hi {guest_label},\n\nThanks for booking at {apt_name}!\n\n\U0001f511 *Online Check-in (required by Italian law)*:\n{checkin_url}\n\n\U0001f6aa *Gate & Door Access* (valid during your stay):\n{access_url}{keypad_block}{tax_block_en}\n\n\U0001f5fa *Self Check-in Guide* (how to reach the apartment):\n{guide_url}\n\nAvailable from {res.check_in.strftime('%b %d')} to {res.check_out.strftime('%b %d, %Y')}.\n\nSee you soon!"""

    food_url = url_for('routes.food_recommendations', _external=True)
    attractions_url = url_for('routes.attractions', _external=True)
    house_rules_url = url_for('routes.house_rules', _external=True)

    # ── Split templates ────────────────────────────────────────────────
    # Part 1: Questura / Online Check-in — to be sent right after booking.
    # Part 2: Access / Gate & Door — to be sent closer to arrival.
    message_it_checkin = f"""Benvenuto a {apt_name}, {guest_label}.

Grazie per aver scelto il nostro appartamento.

\U0001f6cd Soggiorno: dal {res.check_in.strftime('%d/%m/%Y')} al {res.check_out.strftime('%d/%m/%Y')} ({res.nights} notti)
\U0001f465 Ospiti: {res.num_guests}

\U0001f4cb CHECK-IN ONLINE (obbligatorio per legge italiana — registrazione in Questura):
{checkin_url}

\u26a0\ufe0f Ti preghiamo di compilare il modulo con i dati di tutti gli ospiti oppure, in alternativa, di inviarci un documento d'identit\u00e0 valido per ciascuna persona che soggiorner\u00e0.

A presto,
{apt_name}"""

    message_en_checkin = f"""Welcome to {apt_name}, {guest_label}.

Thank you for choosing our apartment.

\U0001f6cd Stay: from {res.check_in.strftime('%b %d, %Y')} to {res.check_out.strftime('%b %d, %Y')} ({res.nights} nights)
\U0001f465 Guests: {res.num_guests}

\U0001f4cb ONLINE CHECK-IN (required by Italian law — Questura registration):
{checkin_url}

\u26a0\ufe0f Please fill in the form with the details of all guests or, alternatively, send us a valid ID document for each person staying.

See you soon,
{apt_name}"""

    message_it_access = f"""Benvenuto a {apt_name}, {guest_label}.

Ecco le istruzioni per accedere all'appartamento.

\U0001f6cd Soggiorno: dal {res.check_in.strftime('%d/%m/%Y')} al {res.check_out.strftime('%d/%m/%Y')} ({res.nights} notti)

\U0001f6aa APRI CANCELLO E PORTA (valido durante il soggiorno):
{access_url}{keypad_block}{tax_block}

\U0001f5fa COME RAGGIUNGERE L'APPARTAMENTO — guida al self check-in:
{guide_url}

\U0001f371 CIBO E BEVANDE — i nostri consigli:
{food_url}

\U0001f3d9 ATTRAZIONI — cosa vedere a Roma:
{attractions_url}

\U0001f4dc REGOLE DELLA CASA:
{house_rules_url}

A presto,
{apt_name}"""

    message_en_access = f"""Welcome to {apt_name}, {guest_label}.

Here are the instructions to access the apartment.

\U0001f6cd Stay: from {res.check_in.strftime('%b %d, %Y')} to {res.check_out.strftime('%b %d, %Y')} ({res.nights} nights)

\U0001f6aa OPEN GATE & DOOR (valid during your stay):
{access_url}{keypad_block}{tax_block_en}

\U0001f5fa SELF CHECK-IN GUIDE — how to reach the apartment:
{guide_url}

\U0001f371 FOOD & DRINKS — our recommendations:
{food_url}

\U0001f3d9 ATTRACTIONS — what to see in Rome:
{attractions_url}

\U0001f4dc HOUSE RULES:
{house_rules_url}

See you soon,
{apt_name}"""

    # Legacy combined templates (kept for backwards compatibility / reference)
    message_it = f"{message_it_checkin}\n\n---\n\n{message_it_access}"
    message_en = f"{message_en_checkin}\n\n---\n\n{message_en_access}"

    return render_template(
        'admin_guest_message.html',
        reservation=res,
        message_it=message_it,
        message_en=message_en,
        message_it_checkin=message_it_checkin,
        message_en_checkin=message_en_checkin,
        message_it_access=message_it_access,
        message_en_access=message_en_access,
        keypad_status=keypad_status,
        tax_amount=tax_amount,
        city_tax_enabled=city_tax_enabled,
        stay_pay_url=stay_pay_url,
        stay_payment=stay_payment,
    )


@bp.route('/admin/communication/guest-message/<int:reservation_id>/pay-tax', methods=['POST'])
@login_required
def admin_pay_tax(reservation_id: int) -> Response | str:
    """Create a Stripe checkout link to collect the city tax for a reservation."""
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(reservation_id)
    apt = get_apartment()

    # Compute the tax amount from the current reservation data so the link
    # always reflects the right number of guests/dates (the stored amount may
    # be stale or unset).
    from app.services.tourist_tax import TouristTaxService

    tax_service = TouristTaxService(apt)
    tax_amount = tax_service.calculate_tax(res) if apt else 0.0
    res.tourist_tax_amount = tax_amount
    db.session.commit()

    session_data = create_tourist_tax_payment_session(res)
    if not session_data:
        current_app.logger.error('Stripe city-tax charge failed for reservation #%s', res.id)
        flash('Failed to create the payment link. Check Stripe configuration or tax amount.', 'danger')
        return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))

    admin_audit_log('city_tax_payment', 'Reservation', res.id, f'Created city tax payment link for €{tax_amount:.2f}')
    return redirect(session_data.url)


@bp.route('/admin/communication/guest-message/<int:reservation_id>/tax-cash', methods=['POST'])
@login_required
def admin_tax_cash(reservation_id: int) -> Response | str:
    """Mark the city tax as paid in cash (no Stripe involved)."""
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(reservation_id)
    res.tourist_tax_paid = True
    db.session.commit()
    admin_audit_log('city_tax_cash', 'Reservation', res.id, 'Marked city tax as paid in cash')
    flash('City tax marked as paid (cash).', 'success')
    return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))


@bp.route('/admin/communication/guest-message/<int:reservation_id>/tax-unpaid', methods=['POST'])
@login_required
def admin_tax_unpaid(reservation_id: int) -> Response | str:
    """Undo a mistaken city-tax payment (cash or card)."""
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(reservation_id)
    res.tourist_tax_paid = False
    db.session.commit()
    admin_audit_log('city_tax_unpaid', 'Reservation', res.id, 'Marked city tax as unpaid')
    flash('City tax marked as unpaid.', 'success')
    return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))


@bp.route('/payment/tourist-tax-success')
def tourist_tax_payment_success() -> Response | str:
    """Landing page after a Stripe city-tax checkout completes."""
    session_id = request.args.get('session_id')
    if not session_id:
        return redirect(url_for('routes.home'))

    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    try:
        checkout_session = stripe.checkout.Session.retrieve(session_id)
    except stripe.error.StripeError:
        flash('Payment verification failed.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))

    meta = checkout_session.get('metadata') or {}
    if meta.get('type') != 'tourist_tax':
        return redirect(url_for('routes.home'))

    res_id = int(meta.get('reservation_id', 0))
    res = Reservation.query.get(res_id)
    if res:
        res.tourist_tax_paid = True
        db.session.commit()

    flash('City tax payment received. Thank you!', 'success')
    return redirect(url_for('routes.admin_dashboard'))


@bp.route('/admin/communication/guest-message/<int:reservation_id>/update', methods=['POST'])
@login_required
def admin_guest_message_update(reservation_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)

    res = Reservation.query.get_or_404(reservation_id)
    guest_name = request.form.get('guest_name', '').strip()
    num_guests = request.form.get('num_guests', type=int)
    guest_city_tax_enabled = request.form.get('guest_city_tax_enabled') == 'on'

    # HH:MM inputs — hours only, dates stay fixed to reservation
    def _clean_hhmm(raw: str | None) -> str | None:
        s = (raw or '').strip()
        if not s:
            return None
        try:
            h_str, m_str = s.split(':')
            h, m = int(h_str), int(m_str)
            if 0 <= h <= 23 and 0 <= m <= 59:
                return f"{h:02d}:{m:02d}"
        except Exception:
            pass
        return None

    raw_in = request.form.get('access_checkin_time', '').strip()
    raw_out = request.form.get('access_checkout_time', '').strip()
    # None means "use default 13:00" (NULL in DB); empty field resets to default
    new_in = _clean_hhmm(raw_in) if raw_in else None
    new_out = _clean_hhmm(raw_out) if raw_out else None
    # validate: if user typed something invalid, reject
    if raw_in and new_in is None:
        flash('Invalid check-in time (use HH:MM).', 'danger')
        return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))
    if raw_out and new_out is None:
        flash('Invalid check-out time (use HH:MM).', 'danger')
        return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))

    old_in = getattr(res, 'access_checkin_time', None)
    old_out = getattr(res, 'access_checkout_time', None)

    if guest_name:
        res.guest_name = guest_name
    if num_guests and 1 <= num_guests <= 4:
        res.num_guests = num_guests
        res.num_adults = num_guests
        res.num_children = 0
    res.guest_city_tax_enabled = guest_city_tax_enabled
    res.access_checkin_time = new_in
    res.access_checkout_time = new_out
    db.session.commit()

    window_changed = (old_in != new_in or old_out != new_out)

    # If window hours changed and a keypad code exists, re-sync it to the new window
    if window_changed and res.keypad_code:
        from app.services.smart_lock import SmartLockError, get_nuki_service
        apt = get_apartment()
        try:
            svc = get_nuki_service(apt) if apt else None
            if svc and svc.is_configured() and res.keypad_auth_id:
                start_utc, end_utc = access_window_utc(res)
                name = f'Res{res.id} {res.guest_name}'.strip()[:20]
                # Preferred: in-place update (avoids 409 race from async delete+create)
                try:
                    svc.update_keypad_code_window(res.keypad_auth_id, name, start_utc, end_utc, code=res.keypad_code)
                    flash(f'Access window updated to {res.access_window_display()}. Keypad {res.keypad_code} re-synced (same code).', 'success')
                except SmartLockError as upd_err:
                    msg = str(upd_err)
                    # Fallback: pure retry of in-place update after wait (keeps same PIN, no delete)
                    # Delete+recreate races with Nuki async and causes 409 again, so we just retry the POST update.
                    current_app.logger.warning('Keypad in-place update failed for res #%s: %s — retrying update', res.id, msg)
                    if '409' in msg or 'Conflict' in msg or '400' in msg or '429' in msg:
                        import time as _time
                        # Nuki Web → device sync is async; backoff before retrying same POST update
                        _time.sleep(5)
                        try:
                            svc.update_keypad_code_window(res.keypad_auth_id, name, start_utc, end_utc, code=res.keypad_code)
                            flash(f'Access window updated to {res.access_window_display()}. Keypad {res.keypad_code} re-synced after retry (same code).', 'success')
                            return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))
                        except Exception as e2:
                            current_app.logger.warning('Retry update still failed for res #%s: %s', res.id, e2)
                            msg = str(e2)
                            # Final fallback: only if retry still 409, do revoke+recreate same code with poll
                            if '409' in msg or 'Conflict' in msg:
                                try:
                                    svc.revoke_keypad_code(res.keypad_auth_id)
                                except SmartLockError:
                                    pass
                                for _ in range(6):
                                    _time.sleep(3)
                                    try:
                                        if not svc.find_keypad_auth_id(res.keypad_code, attempts=1):
                                            break
                                    except Exception:
                                        pass
                                import requests
                                payload = {
                                    'name': name,
                                    'type': 13,
                                    'code': int(res.keypad_code),
                                    'smartlockIds': [int(apt.nuki_smartlock_id)],
                                    'allowedFromDate': start_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                                    'allowedUntilDate': end_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z'),
                                    'allowedWeekDays': 127,
                                    'allowedFromTime': 0,
                                    'allowedUntilTime': 0,
                                }
                                try:
                                    resp = requests.put(f'{svc.base_url}/smartlock/auth', headers=svc._get_headers(), json=payload, timeout=15)
                                    resp.raise_for_status()
                                    res.keypad_auth_id = svc.find_keypad_auth_id(res.keypad_code)
                                    res.keypad_created_at = datetime.utcnow()
                                    db.session.commit()
                                    flash(f'Access window updated to {res.access_window_display()}. Keypad {res.keypad_code} re-created after 409.', 'success')
                                    return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))
                                except Exception as e3:
                                    e2 = e3
                            # Last resort: new random PIN
                            try:
                                try:
                                    svc.revoke_keypad_code(res.keypad_auth_id)
                                except Exception:
                                    pass
                                new_code = svc.create_keypad_code(name, start_utc, end_utc)
                                res.keypad_code = new_code
                                res.keypad_auth_id = svc.find_keypad_auth_id(new_code)
                                res.keypad_created_at = datetime.utcnow()
                                db.session.commit()
                                flash(f'Access window updated to {res.access_window_display()}. Old PIN conflicted (409), new keypad {new_code} generated — share it with the guest.', 'warning')
                            except Exception as e3:
                                raise SmartLockError(f'Update 409 and recreate failed: {e2}; new code also failed: {e3}')
                    else:
                        raise
            elif svc and svc.is_configured():
                # No auth_id yet (not synced) — just note; next revoke/create will use new window
                flash(f'Access window updated to {res.access_window_display()}. Keypad will use new window on next sync.', 'info')
            else:
                flash(f'Access window updated to {res.access_window_display()}. Generate a new keypad code to apply it to the door.', 'warning')
        except Exception as e:
            current_app.logger.warning('Keypad re-sync failed after window change for res #%s: %s', res.id, e)
            flash(f'Access window saved ({res.access_window_display()}), but keypad re-sync failed: {e}. Revoke and regenerate the code.', 'warning')
        admin_audit_log('update_access_window', 'Reservation', res.id,
                        f'{old_in or "13:00"}→{new_in or "13:00"} , {old_out or "13:00"}→{new_out or "13:00"}')
        return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))

    # Even if window didn't change, detect orphaned keypad (deleted on Nuki but still in DB) and offer fix
    if not window_changed and res.keypad_code:
        from app.services.smart_lock import SmartLockError, get_nuki_service
        apt = get_apartment()
        svc = get_nuki_service(apt) if apt and apt.nuki_enabled else None
        if svc and svc.is_configured() and res.keypad_auth_id:
            try:
                found = svc.find_keypad_auth_id(res.keypad_code, attempts=1)
                if not found:
                    # Auth missing on Nuki (e.g. revoked by previous 409 flow) — clear stale id so UI shows "generate"
                    current_app.logger.warning('Orphaned keypad detected for res #%s (code %s auth %s not on Nuki) — clearing', res.id, res.keypad_code, res.keypad_auth_id)
                    res.keypad_auth_id = None
                    db.session.commit()
                    flash(f'Keypad {res.keypad_code} was deleted from Nuki (409 race). Window {res.access_window_display()} is saved. Click “Re-generate keypad” below or use Dashboard → 🔢 to recreate it with the new window.', 'warning')
                    admin_audit_log('detect_orphaned_keypad', 'Reservation', res.id, f'Code {res.keypad_code} orphaned, cleared auth_id')
                    return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))
            except Exception:
                pass

    admin_audit_log('edit_reservation', 'Reservation', res.id, 'Updated guest message details')
    flash('Reservation details updated.', 'success')
    return redirect(url_for('routes.admin_guest_message', reservation_id=reservation_id))


# ── Notifications ─────────────────────────────────────────────────────────────


@bp.route('/admin/notifications')
@login_required
def admin_notifications() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    page = request.args.get('page', 1, type=int)
    notifications = Notification.query.order_by(Notification.created_at.desc()).paginate(
        page=page, per_page=30, error_out=False
    )
    return render_template('admin_notifications.html', notifications=notifications)


@bp.route('/admin/notifications/mark-read/<int:notif_id>', methods=['POST'])
@login_required
def admin_mark_notification_read(notif_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    notif = Notification.query.get_or_404(notif_id)
    notif.is_read = True
    db.session.commit()
    return redirect(url_for('routes.admin_notifications'))


@bp.route('/admin/notifications/mark-all-read', methods=['POST'])
@login_required
def admin_mark_all_read() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    Notification.query.filter_by(is_read=False).update({'is_read': True})
    db.session.commit()
    flash('All notifications marked as read.', 'success')
    return redirect(url_for('routes.admin_notifications'))


# ── iCal Feeds ────────────────────────────────────────────────────────────────


@bp.route('/admin/ical-feeds')
@login_required
def admin_ical_feeds() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    feeds = ICalFeed.query.all()
    from app.services.ical_sync import get_blocked_dates

    blocked_dates = get_blocked_dates() or []
    return render_template('admin_ical_feeds.html', feeds=feeds, blocked_dates=blocked_dates)


@bp.route('/admin/ical-feeds/create', methods=['POST'])
@login_required
def admin_ical_create() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    url = request.form.get('url', '').strip()
    source = request.form.get('source', '').strip()
    if url and source:
        feed = ICalFeed(url=url, source=source)
        db.session.add(feed)
        db.session.commit()
        admin_audit_log('create_ical_feed', 'ICalFeed', feed.id, f'Added {source} feed')
        flash(f'{source} feed added.', 'success')
    return redirect(url_for('routes.admin_ical_feeds'))


# ── Balance Payment (Deposit → Full) ──────────────────────────────────────────


@bp.route('/admin/charge-balance/<int:res_id>', methods=['POST'])
@login_required
def admin_charge_balance(res_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    res = Reservation.query.get_or_404(res_id)
    if res.payment_status != 'deposit_paid':
        flash('Reservation does not have an outstanding balance.', 'warning')
        return redirect(url_for('routes.admin_dashboard'))

    remaining = get_reservation_amounts(res)['balance']
    if remaining <= 0:
        flash('No balance remaining.', 'info')
        return redirect(url_for('routes.admin_dashboard'))

    session_data = create_balance_payment_session(res)
    if not session_data:
        current_app.logger.error('Stripe balance charge failed for reservation #%s', res.id)
        flash('Failed to create payment link. Check Stripe configuration.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))

    admin_audit_log('charge_balance', 'Reservation', res.id,
                    f'Created balance payment link for €{remaining:.2f}')
    flash(f'Payment link created. Share with guest: {session_data.url}', 'success')
    return redirect(session_data.url)


@bp.route('/payment/balance-success')
def balance_payment_success() -> Response | str:
    session_id = request.args.get('session_id')
    if not session_id:
        return redirect(url_for('routes.home'))

    stripe.api_key = current_app.config.get('STRIPE_SECRET_KEY')
    try:
        checkout_session = stripe.checkout.Session.retrieve(session_id)
    except stripe.error.StripeError:
        flash('Payment verification failed.', 'danger')
        return redirect(url_for('routes.admin_dashboard'))

    meta = checkout_session.get('metadata') or {}
    if meta.get('type') != 'balance_payment':
        return redirect(url_for('routes.home'))

    res_id = int(meta.get('reservation_id', 0))
    res = Reservation.query.get(res_id)
    if not res:
        return redirect(url_for('routes.home'))

    res.payment_status = 'paid'
    remaining = get_reservation_amounts(res)['balance']
    res.amount_paid = round((res.amount_paid or 0.0) + remaining, 2)
    res.balance_payment_intent_id = checkout_session.get('payment_intent')
    db.session.commit()

    from app.routes.helpers import send_payment_verified_email
    try:
        send_payment_verified_email(res)
    except Exception as exc:
        current_app.logger.error('Balance payment email failed: %s', exc)

    flash('Balance payment received. Reservation is now fully paid.', 'success')
    return redirect(url_for('routes.booking_confirmed', reservation_id=res.id))


# ── Audit Log ──────────────────────────────────────────────────────────────────


@bp.route('/admin/audit-log')
@login_required
def admin_audit_log_view() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    page = request.args.get('page', 1, type=int)
    search = request.args.get('search', '').strip()
    admin_filter = request.args.get('admin', '').strip()
    entity_filter = request.args.get('entity', '').strip()
    date_from = request.args.get('date_from', '').strip()

    query = AuditLog.query

    if search:
        query = query.filter(
            db.or_(
                AuditLog.action.ilike(f'%{search}%'),
                AuditLog.details.ilike(f'%{search}%'),
            )
        )
    if admin_filter:
        query = query.filter(AuditLog.admin_user == admin_filter)
    if entity_filter:
        query = query.filter(AuditLog.entity_type == entity_filter)
    if date_from:
        try:
            dt = datetime.strptime(date_from, '%Y-%m-%d')
            query = query.filter(AuditLog.created_at >= dt)
        except ValueError:
            pass

    logs = query.order_by(AuditLog.created_at.desc()).paginate(page=page, per_page=50, error_out=False)
    return render_template(
        'admin_audit_log.html',
        logs=logs,
        search=search,
        admin_filter=admin_filter,
        entity_filter=entity_filter,
        date_from=date_from,
    )


# ── Cleaning Access ──────────────────────────────────────────────────────────


def _cleaning_gap_windows() -> list[dict]:
    """Return upcoming reservations with a computed cleaning window:
    check-out 13:00 -> next check-in 13:00 (Europe/Rome). Used to pre-fill
    the cleaning-access create form."""
    from datetime import datetime as _dt

    upcoming = (
        Reservation.query.filter(Reservation.status.in_(['pending', 'confirmed']))
        .order_by(Reservation.check_in.asc())
        .all()
    )
    windows = []
    for i, res in enumerate(upcoming):
        nxt = next((o for o in upcoming[i + 1 :] if o.check_in >= res.check_out), None)
        start = _dt(res.check_out.year, res.check_out.month, res.check_out.day, 13, 0)
        end = (
            _dt(nxt.check_in.year, nxt.check_in.month, nxt.check_in.day, 13, 0)
            if nxt
            else start + timedelta(hours=6)
        )
        windows.append(
            {
                'id': res.id,
                'guest': res.guest_name,
                'check_in': res.check_in.isoformat(),
                'check_out': res.check_out.isoformat(),
                'starts_at': start.isoformat(),
                'ends_at': end.isoformat(),
                'label': f'Cleaning {res.check_out.strftime("%d/%m")} — {res.guest_name}',
            }
        )
    return windows


def _parse_local_dt(raw: str) -> datetime | None:
    """Parse a ``datetime-local`` input into a naive Europe/Rome datetime."""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw)
    except ValueError:
        return None


def _local_naive_to_utc(dt: datetime):
    """Convert a naive Europe/Rome datetime to aware UTC."""
    return dt.replace(tzinfo=_rome_zone()).astimezone(UTC)


@bp.route('/admin/cleaning-access')
@login_required
def admin_cleaning_access() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    apartment = get_apartment()
    items = CleaningAccess.query.order_by(CleaningAccess.created_at.desc()).all()
    gaps = _cleaning_gap_windows()
    nuki_configured = bool(apartment and apartment.nuki_enabled)
    return render_template(
        'admin_cleaning_access.html',
        items=items,
        gaps=gaps,
        nuki_configured=nuki_configured,
    )


@bp.route('/admin/cleaning-access/create', methods=['POST'])
@login_required
def admin_cleaning_access_create() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    label = request.form.get('label', '').strip()
    message = request.form.get('message', '').strip() or None
    starts_at = _parse_local_dt(request.form.get('starts_at', ''))
    ends_at = _parse_local_dt(request.form.get('ends_at', ''))
    reservation_id = request.form.get('reservation_id', type=int) or None

    if not label:
        flash('A label is required (e.g. "Cleaning 24/08").', 'danger')
        return redirect(url_for('routes.admin_cleaning_access'))
    if starts_at and ends_at and ends_at <= starts_at:
        flash('The end time must be after the start time.', 'danger')
        return redirect(url_for('routes.admin_cleaning_access'))

    item = CleaningAccess(
        label=label,
        message=message,
        starts_at=starts_at,
        ends_at=ends_at,
        reservation_id=reservation_id,
        auto_generated=bool(reservation_id),
        active=True,
    )
    item.generate_token()
    db.session.add(item)
    db.session.commit()
    admin_audit_log('create_cleaning_access', 'CleaningAccess', item.id, label)
    flash(f'Cleaning access "{label}" created.', 'success')
    return redirect(url_for('routes.admin_cleaning_access'))


@bp.route('/admin/cleaning-access/<int:item_id>/toggle', methods=['POST'])
@login_required
def admin_cleaning_access_toggle(item_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    item = CleaningAccess.query.get_or_404(item_id)
    item.active = not item.active
    db.session.commit()
    admin_audit_log('toggle_cleaning_access', 'CleaningAccess', item.id, f'active={item.active}')
    flash(f'"{item.label}" is now {"active" if item.active else "disabled"}.', 'success')
    return redirect(url_for('routes.admin_cleaning_access'))


@bp.route('/admin/cleaning-access/<int:item_id>/generate-keypad', methods=['POST'])
@login_required
def admin_cleaning_access_generate_keypad(item_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    item = CleaningAccess.query.get_or_404(item_id)

    from app.services.smart_lock import SmartLockError, get_nuki_service

    apartment = get_apartment()
    if not apartment:
        flash('No apartment configured.', 'danger')
        return redirect(url_for('routes.admin_cleaning_access'))

    svc = get_nuki_service(apartment)
    if not svc.is_configured():
        flash('Nuki door not configured. Set it up on the Smart Access page.', 'danger')
        return redirect(url_for('routes.admin_cleaning_access'))

    if not item.starts_at or not item.ends_at:
        flash('Set the start and end times before generating a keypad code.', 'danger')
        return redirect(url_for('routes.admin_cleaning_access'))

    try:
        start_utc = _local_naive_to_utc(item.starts_at)
        end_utc = _local_naive_to_utc(item.ends_at)
        name = f'Cleaning {item.label}'[:20]
        code = svc.create_keypad_code(name, start_utc, end_utc)
        item.keypad_code = code
        item.keypad_created_at = datetime.utcnow()
        item.keypad_auth_id = svc.find_keypad_auth_id(code)
        db.session.commit()
        flash(
            f'Keypad code {code} created for "{item.label}". Valid until '
            f'{item.ends_at.strftime("%d/%m/%Y %H:%M")} (Rome).',
            'success',
        )
        if not item.keypad_auth_id:
            flash('Note: accepted but not yet confirmed on the Nuki device; it will be revocable once it syncs.', 'warning')
    except SmartLockError as e:
        flash(f'Failed to create keypad code: {e}', 'danger')

    return redirect(url_for('routes.admin_cleaning_access'))


@bp.route('/admin/cleaning-access/<int:item_id>/revoke-keypad', methods=['POST'])
@login_required
def admin_cleaning_access_revoke_keypad(item_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    item = CleaningAccess.query.get_or_404(item_id)

    from app.services.smart_lock import SmartLockError, get_nuki_service

    if item.keypad_auth_id:
        apartment = get_apartment()
        try:
            svc = get_nuki_service(apartment) if apartment else None
            if svc and svc.is_configured():
                svc.revoke_keypad_code(item.keypad_auth_id)
        except SmartLockError as e:
            flash(f'Failed to revoke keypad code on Nuki: {e}', 'danger')

    item.keypad_code = None
    item.keypad_auth_id = None
    item.keypad_created_at = None
    db.session.commit()
    flash(f'Keypad code revoked for "{item.label}".', 'success')
    return redirect(url_for('routes.admin_cleaning_access'))


@bp.route('/admin/cleaning-access/<int:item_id>/delete', methods=['POST'])
@login_required
def admin_cleaning_access_delete(item_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    item = CleaningAccess.query.get_or_404(item_id)

    from app.services.smart_lock import SmartLockError, get_nuki_service

    if item.keypad_auth_id:
        apartment = get_apartment()
        try:
            svc = get_nuki_service(apartment) if apartment else None
            if svc and svc.is_configured():
                svc.revoke_keypad_code(item.keypad_auth_id)
        except SmartLockError:
            pass

    admin_audit_log('delete_cleaning_access', 'CleaningAccess', item.id, item.label)
    db.session.delete(item)
    db.session.commit()
    flash(f'Cleaning access "{item.label}" deleted.', 'success')
    return redirect(url_for('routes.admin_cleaning_access'))


@bp.route('/admin/cleaning-access/<int:item_id>/preview')
@login_required
def admin_cleaning_access_preview(item_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    item = CleaningAccess.query.get_or_404(item_id)
    apartment = get_apartment()
    gate_configured = bool(apartment and apartment.shelly_enabled)
    return render_template(
        'cleaning_access.html',
        item=item,
        apartment=apartment,
        gate_configured=gate_configured,
        preview=True,
    )


# ── MRZ Extractor Test ────────────────────────────────────────────────────────


@bp.route('/admin/mrz-extractor', methods=['GET', 'POST'])
@login_required
def admin_mrz_extractor() -> Response | str:
    if not current_user.is_admin:
        abort(403)

    result = None
    error = None
    preview_uri = None

    if request.method == 'POST':
        file = request.files.get('document_image')
        if not file or not file.filename:
            error = _('Please choose an image or PDF to upload.')
        elif file.content_length and file.content_length > 8 * 1024 * 1024:
            error = _('File too large (max 8 MB).')
        else:
            data = file.read()
            if len(data) > 8 * 1024 * 1024:
                error = _('File too large (max 8 MB).')
            elif not data:
                error = _('The uploaded file is empty.')
            else:
                from app.services.mrz_extractor import extract_mrz, preview_data_uri

                result = extract_mrz(data)
                if result.ok:
                    preview_uri = preview_data_uri(data)

    return render_template(
        'admin_mrz_extractor.html',
        result=result,
        error=error,
        preview_uri=preview_uri,
    )


# ── Ricevute fiscali (solo direct/stripe) ─────────────────────────────────────


@bp.route('/admin/receipts')
@login_required
def admin_receipts() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.models import Receipt
    from app.services.receipts import suggest_ota_amounts

    receipts = Receipt.query.order_by(Receipt.year.desc(), Receipt.sequence.desc()).all()
    # all non-cancelled, non-block reservations without receipt yet (direct + OTA)
    pending_all = Reservation.query.filter(
        Reservation.status != 'cancelled',
        Reservation.is_block.is_(False),
    ).order_by(Reservation.check_in.desc()).all()
    pending_all = [r for r in pending_all if not getattr(r, 'receipt', None)]
    pending_direct = [r for r in pending_all if (r.source or 'direct') in ('direct', 'stripe')]
    pending_ota = [r for r in pending_all if (r.source or '') not in ('direct', 'stripe')]
    # prefill OTA: gross/net/guest/code from Earning when available
    ota_suggest = {}
    for r in pending_ota:
        try:
            ota_suggest[r.id] = suggest_ota_amounts(r)
        except Exception:
            ota_suggest[r.id] = {'gross': float(r.total_price or 0), 'net': None, 'guest': None, 'code': r.external_uid}
    apartment = get_apartment()
    # ultima per anno per logica delete-solo-ultima
    max_seq_by_year = {}
    for rc in receipts:
        max_seq_by_year[rc.year] = max(max_seq_by_year.get(rc.year, 0), rc.sequence)
    return render_template('admin_receipts.html', receipts=receipts, pending=pending_direct, pending_ota=pending_ota, ota_suggest=ota_suggest, apartment=apartment, max_seq_by_year=max_seq_by_year)


@bp.route('/admin/receipts/create/<int:reservation_id>', methods=['POST'])
@login_required
def admin_create_receipt(reservation_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    res = Reservation.query.get_or_404(reservation_id)
    from app.services.receipts import create_or_get_receipt

    is_direct = (res.source or 'direct') in ('direct', 'stripe')
    # Intestazione azienda (opzionale, direct + OTA): quietanza intestata a
    # società/ente. Va rilevata PRIMA dei dati ospite: in questo modo
    # l'indirizzo del soggiornante non viene scritto sulla prenotazione
    # (non è un dato fiscale della quietanza — contano P.IVA e sede legale).
    entity_type = 'company' if request.form.get('entity_company') else 'person'
    is_company = entity_type == 'company'
    # allow admin to override guest billing data inline
    if request.form.get('guest_full_name', '').strip():
        full = request.form.get('guest_full_name', '').strip()
        res.guest_name = full
        # split for Questura if generic/empty
        if ' ' in full and (not res.guest_first_name or 'Guest' in (res.guest_name or '')):
            parts = full.split()
            res.guest_first_name = parts[0]
            res.guest_surname = ' '.join(parts[1:])
    if not is_company:
        if request.form.get('guest_residence_address'):
            res.guest_residence_address = request.form.get('guest_residence_address', '').strip() or None
        if request.form.get('guest_residence_city'):
            res.guest_residence_city = request.form.get('guest_residence_city', '').strip() or None
        if request.form.get('guest_residence_zip'):
            res.guest_residence_zip = request.form.get('guest_residence_zip', '').strip() or None
        if request.form.get('guest_residence_country'):
            res.guest_residence_country = request.form.get('guest_residence_country', '').strip() or None
    if request.form.get('guest_codice_fiscale'):
        res.guest_codice_fiscale = request.form.get('guest_codice_fiscale', '').strip().upper() or None
    # tassa soggiorno manuale (vale per direct e OTA — aggiorna compliance report)
    new_tax_raw = request.form.get('tourist_tax_amount', '').strip()
    new_tax = None
    if new_tax_raw:
        try:
            new_tax = float(new_tax_raw.replace(',', '.'))
            res.tourist_tax_amount = new_tax
        except ValueError:
            flash('Importo tassa non valido — uso valore prenotazione.', 'warning')
            new_tax = None
    # importo soggiorno manuale: per OTA è il LORDO ospite (non tocca total_price netto dashboard);
    # per direct resta informativo (la ricevuta usa comunque il netto prenotazione se vuoto)
    new_stay_raw = request.form.get('stay_amount', '').strip()
    new_stay = None
    if new_tax_raw or new_stay_raw or request.form.get('guest_full_name', '').strip() or request.form.get('guest_residence_address') or request.form.get('guest_codice_fiscale'):
        db.session.commit()
    if new_stay_raw:
        try:
            new_stay = float(new_stay_raw.replace(',', '.'))
            if new_stay <= 0:
                raise ValueError('zero')
        except ValueError:
            flash('Importo soggiorno non valido.', 'danger')
            return redirect(url_for('routes.admin_receipts'))

    pay_method_raw = request.form.get('payment_method', '').strip() or None
    # default metodo: per OTA la piattaforma, per direct Stripe/BB esistente
    if not pay_method_raw and not is_direct:
        pay_method_raw = (res.source or '').strip() or None
    guest_name_override = request.form.get('guest_full_name', '').strip() or None

    # Intestazione azienda (opzionale, direct + OTA) — entity_type già calcolato sopra
    company_name = request.form.get('company_name', '').strip() or None
    company_vat = request.form.get('company_vat', '').strip() or None
    company_address = request.form.get('company_address', '').strip() or None
    if is_company and not guest_name_override:
        flash('Intestazione azienda: indica il nome del soggiornante (dipendente) — serve a identificare chi ha usufruito dell’alloggio.', 'warning')

    bollo_id = request.form.get('bollo_id', '').strip() or None
    # Bollo: sopra 77,47€ il timbro c'è sempre (pagato dal locatore),
    # mai incluso nel totale — nessun calcolo da fare qui.
    try:
        receipt = create_or_get_receipt(
            res,
            bollo_id=bollo_id,
            stay_amount=new_stay,
            tourist_tax_amount=new_tax,
            guest_full_name=guest_name_override,
            payment_method=pay_method_raw,
            entity_type=entity_type,
            company_name=company_name,
            company_vat=company_vat,
            company_address=company_address,
        )
        # foto marca fisica dal tabaccaio — opzionale, per-ricevuta (sovrascrive template)
        bollo_file = request.files.get('bollo_image')
        if bollo_file and bollo_file.filename:
            try:
                from app.services.receipts import save_bollo_image
                save_bollo_image(bollo_file, receipt)
            except ValueError as ve:
                flash(str(ve), 'warning')
            except Exception as ie:
                current_app.logger.warning(f'Bollo image save failed for receipt {receipt.id}: {ie}')
                flash(f'Ricevuta creata ma foto marca non salvata: {ie}', 'warning')
        admin_audit_log('create_receipt', 'Receipt', receipt.id, f'{receipt.receipt_number} for res {res.id}')
        flash(f'Ricevuta {receipt.receipt_number} creata per prenotazione #{res.id}.', 'success')
    except ValueError as e:
        flash(str(e), 'danger')
    except Exception as e:
        current_app.logger.exception('Receipt create failed')
        flash(f'Errore creazione ricevuta: {e}', 'danger')
    return redirect(url_for('routes.admin_receipts'))


@bp.route('/admin/receipts/<int:receipt_id>')
@login_required
def admin_view_receipt(receipt_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.models import Receipt

    receipt = Receipt.query.get_or_404(receipt_id)
    return render_template('admin_receipt_view.html', receipt=receipt)


@bp.route('/admin/receipts/<int:receipt_id>.pdf')
@login_required
def admin_receipt_pdf(receipt_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.models import Receipt
    from app.services.receipts import generate_receipt_pdf_bytes

    receipt = Receipt.query.get_or_404(receipt_id)
    pdf_bytes = generate_receipt_pdf_bytes(receipt)
    return Response(
        pdf_bytes,
        mimetype='application/pdf',
        headers={'Content-Disposition': f'inline; filename="Ricevuta_{receipt.receipt_number.replace("/", "-")}_{receipt.guest_full_name or receipt.reservation_id}.pdf"'},
    )


@bp.route('/admin/receipts/<int:receipt_id>/bollo-image')
@login_required
def admin_receipt_bollo_image(receipt_id: int):
    if not current_user.is_admin:
        abort(403)
    from app.models import Receipt
    from app.services.receipts import get_bollo_image_path, MARCA_BOLLO_IMAGE
    from flask import send_file
    receipt = Receipt.query.get_or_404(receipt_id)
    path = get_bollo_image_path(receipt)
    if path and os.path.exists(path):
        return send_file(path, mimetype='image/png', max_age=0)
    # fallback template
    if os.path.exists(MARCA_BOLLO_IMAGE):
        return send_file(MARCA_BOLLO_IMAGE, mimetype='image/png', max_age=0)
    abort(404)


@bp.route('/admin/receipts/<int:receipt_id>/bollo', methods=['POST'])
@login_required
def admin_receipt_bollo(receipt_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.models import Receipt
    from app.services.receipts import update_receipt_bollo, save_bollo_image

    receipt = Receipt.query.get_or_404(receipt_id)
    bollo_id = request.form.get('bollo_id', '').strip()
    try:
        update_receipt_bollo(receipt, bollo_id)
        # sopra soglia il timbro c'è sempre (pagato dal locatore) — assicura visibilità
        if (receipt.stay_amount or 0) > 77.47 and not receipt.bollo_required:
            receipt.bollo_required = True
            db.session.commit()
        # anche foto marca fisica se caricata in update
        bollo_file = request.files.get('bollo_image')
        if bollo_file and bollo_file.filename:
            try:
                save_bollo_image(bollo_file, receipt)
                flash('Foto marca da bollo caricata.', 'success')
            except ValueError as ve:
                flash(str(ve), 'warning')
        else:
            flash('Codice marca da bollo aggiornato.', 'success')
        admin_audit_log('update_bollo', 'Receipt', receipt.id, f'bollo {bollo_id} img={bool(bollo_file and bollo_file.filename)}')
    except ValueError as e:
        flash(str(e), 'danger')
    return redirect(url_for('routes.admin_receipts'))


@bp.route('/admin/receipts/<int:receipt_id>/delete', methods=['POST'])
@login_required
def admin_receipt_delete(receipt_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.models import Receipt

    receipt = Receipt.query.get_or_404(receipt_id)
    if receipt.is_confirmed:
        flash(f'Ricevuta {receipt.receipt_number} già confermata — non eliminabile.', 'danger')
        return redirect(url_for('routes.admin_receipts'))
    # solo ultima della serie annuale
    max_seq = db.session.query(db.func.max(Receipt.sequence)).filter(Receipt.year == receipt.year).scalar()
    if receipt.sequence != max_seq:
        flash(f'Solo l\'ultima ricevuta ({max_seq:02d}/{receipt.year}) è eliminabile per evitare buchi. Questa è {receipt.receipt_number}.', 'danger')
        return redirect(url_for('routes.admin_receipts'))
    # rimuovi anche foto marca fisica se presente
    bollo_path = getattr(receipt, 'bollo_image_path', None)
    if bollo_path:
        try:
            abs_p = bollo_path if os.path.isabs(bollo_path) else os.path.normpath(os.path.join(current_app.root_path, "..", bollo_path))
            if os.path.exists(abs_p):
                os.remove(abs_p)
        except Exception:
            pass
        # anche convention fallback
        try:
            from app.services.receipts import BOLLO_UPLOAD_DIR
            for ext in (".png", ".jpg", ".jpeg", ".webp"):
                cand = os.path.join(BOLLO_UPLOAD_DIR, f"bollo_{receipt.id}{ext}")
                if os.path.exists(cand):
                    os.remove(cand)
        except Exception:
            pass
    db.session.delete(receipt)
    db.session.commit()
    admin_audit_log('delete_receipt', 'Receipt', receipt_id, f'Deleted {receipt.receipt_number}')
    flash(f'Ricevuta {receipt.receipt_number} eliminata — la numerazione torna indietro, la prossima sarà {receipt.receipt_number}.', 'info')
    return redirect(url_for('routes.admin_receipts'))


@bp.route('/admin/receipts/<int:receipt_id>/confirm', methods=['POST'])
@login_required
def admin_receipt_confirm(receipt_id: int) -> Response | str:
    if not current_user.is_admin:
        abort(403)
    from app.models import Receipt
    from datetime import datetime

    receipt = Receipt.query.get_or_404(receipt_id)
    if receipt.is_confirmed:
        flash(f'Ricevuta {receipt.receipt_number} già confermata.', 'info')
        return redirect(url_for('routes.admin_receipts'))
    receipt.is_confirmed = True
    receipt.confirmed_at = datetime.utcnow()
    db.session.commit()
    admin_audit_log('confirm_receipt', 'Receipt', receipt.id, f'Confirmed {receipt.receipt_number}')
    flash(f'Ricevuta {receipt.receipt_number} confermata e bloccata — non più eliminabile.', 'success')
    return redirect(url_for('routes.admin_receipts'))


@bp.route('/admin/receipts/fix-last', methods=['POST'])
@login_required
def admin_fix_last() -> Response | str:
    """Corregge l'ultima prenotazione senza ricevuta confermata (generico, non solo #80).
    Converte lordo -> netto se necessario e permette di modificare importi manualmente."""
    if not current_user.is_admin:
        abort(403)
    from app.models import Receipt

    reservation_id = request.form.get('reservation_id', type=int)
    # se passato id specifico, usa quello, altrimenti ultima pending
    if reservation_id:
        r = Reservation.query.get(reservation_id)
    else:
        r = (Reservation.query.filter(Reservation.source.in_(['direct', 'stripe']), Reservation.status != 'cancelled')
             .order_by(Reservation.id.desc()).first())
        # preferisci quella senza ricevuta confermata
        if r and getattr(r, 'receipt', None) and r.receipt.is_confirmed:
            r = (Reservation.query.filter(Reservation.source.in_(['direct', 'stripe']), Reservation.status != 'cancelled')
                 .outerjoin(Receipt).filter(db.or_(Receipt.id.is_(None), Receipt.is_confirmed.is_(False)))
                 .order_by(Reservation.id.desc()).first())

    if not r:
        flash('Nessuna prenotazione da correggere.', 'danger')
        return redirect(url_for('routes.admin_receipts'))

    # campi opzionali dal form: se presenti sovrascrivono
    try:
        new_total = request.form.get('new_total_price', '').strip()
        new_tax = request.form.get('new_tourist_tax', '').strip()
        if new_total:
            r.total_price = float(new_total.replace(',', '.'))
        if new_tax:
            r.tourist_tax_amount = float(new_tax.replace(',', '.'))
        # se nessun override ma è caso lordo (amount_paid == total_price), fai auto-fix lordo->netto
        is_lordo = r.amount_paid and abs(float(r.amount_paid) - float(r.total_price or 0)) < 0.01 and (r.tourist_tax_amount or 0) > 0
        if not new_total and not new_tax and is_lordo:
            tax = float(r.tourist_tax_amount or 0)
            gross = float(r.total_price or 0)
            net = round(gross - tax - (2.0 if gross - tax > 77.47 else 0.0), 2)
            r.total_price = net
        db.session.commit()
        # elimina ricevuta bozza non confermata per rigenerare
        rec = Receipt.query.filter_by(reservation_id=r.id).first()
        if rec and not rec.is_confirmed:
            num = rec.receipt_number
            db.session.delete(rec)
            db.session.commit()
            admin_audit_log('fix_last', 'Reservation', r.id, f'corretto -> netto {r.total_price}, eliminata {num}')
            flash(f'Prenotazione #{r.id} corretta a netto {r.total_price:.2f} (tassa {r.tourist_tax_amount:.2f}), ricevuta {num} eliminata. Rigenera.', 'success')
        else:
            admin_audit_log('fix_last', 'Reservation', r.id, f'corretto netto {r.total_price}')
            flash(f'Prenotazione #{r.id} corretta: imponibile {r.total_price:.2f}, tassa {r.tourist_tax_amount:.2f}. Genera ricevuta.', 'success')
    except Exception as e:
        flash(f'Errore fix: {e}', 'danger')
    return redirect(url_for('routes.admin_receipts'))


# compat: mantieni /fix-80 che ora chiama fix-last
@bp.route('/admin/receipts/fix-80', methods=['POST'])
@login_required
def admin_fix_80() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    # delega a fix-last con id 80
    request.form = request.form.copy()
    request.form['reservation_id'] = '80'
    return admin_fix_last()


@bp.route('/admin/receipts/host-config', methods=['POST'])
@login_required
def admin_receipt_host_config() -> Response | str:
    if not current_user.is_admin:
        abort(403)
    apt = get_apartment()
    if not apt:
        apt = Apartment(name='Lotto 235 Garbatella', price_per_night=130.00)
        db.session.add(apt)
    apt.host_full_name = request.form.get('host_full_name', '').strip() or None
    apt.host_codice_fiscale = request.form.get('host_codice_fiscale', '').strip().upper() or None
    apt.host_address = request.form.get('host_address', '').strip() or None
    apt.cin_code = request.form.get('cin_code', '').strip() or apt.cin_code
    apt.cir_code = request.form.get('cir_code', '').strip() or apt.cir_code
    db.session.commit()
    admin_audit_log('update_host_receipt', 'Apartment', apt.id, f'Host {apt.host_full_name}')
    flash('Dati emittente ricevuta aggiornati.', 'success')
    return redirect(url_for('routes.admin_receipts'))
