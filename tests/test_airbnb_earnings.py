"""Airbnb earnings CSV parser — ambiguous DD/MM vs MM/DD dates."""

from datetime import date

from app import db
from app.models import Earning, Reservation
from app.services.airbnb_earnings import parse_earnings_csv
from tests.conftest import login_admin

SAMPLE_CSV = (
    'Date,Type,Confirmation code,Booking date,Start date,End date,Nights,Guest,Listing,'
    'Gross earnings,Amount,Service fee,Cleaning fee,Airbnb remitted tax,Currency\n'
    '31/12/2026,Reservation,6331430299,01/12/2026,31/12/2026,02/01/2027,2,'
    'MARIE HELENE CASTRIGNANO,Lotto 235 Garbatella,250.00,205.20,48.82,0,0,EUR\n'
)


def test_parse_dd_mm_dates_uses_nights_to_disambiguate():
    result = parse_earnings_csv(SAMPLE_CSV)
    entry = result['per_code'][0]

    # "02/01/2027" is Jan 2 (DD/MM), not Feb 1 (MM/DD): the 2-night stay proves it.
    assert entry['start'] == date(2026, 12, 31)
    assert entry['end'] == date(2027, 1, 2)
    assert entry['nights'] == 2
    assert entry['net'] == 205.20


def test_upload_links_new_booking_for_reused_dates(client, app):
    with app.app_context():
        res = Reservation(
            guest_name='Airbnb Guest (HM4R8NMCZ)',
            check_in=date(2026, 12, 31),
            check_out=date(2027, 1, 2),
            num_guests=2,
            status='confirmed',
            source='airbnb',
            external_uid='ical-uid-new-booking',
            is_block=False,
            total_price=0.0,
            payment_status='n/a',
            payment_method='automatic',
        )
        db.session.add(res)
        db.session.commit()
        res_id = res.id

    login_admin(client)
    resp = client.post('/admin/earnings', data={'csv_text': SAMPLE_CSV}, follow_redirects=True)
    assert resp.status_code == 200

    with app.app_context():
        earn = Earning.query.filter_by(platform='airbnb', confirmation_code='6331430299').first()
        assert earn is not None
        assert earn.start_date == date(2026, 12, 31)
        assert earn.end_date == date(2027, 1, 2)
        assert earn.reservation_id == res_id

        res = db.session.get(Reservation, res_id)
        assert res.status == 'confirmed'
        assert res.guest_name == 'MARIE HELENE CASTRIGNANO'
        assert res.total_price == 205.20
        assert res.amount_paid == 205.20
        assert res.payment_status == 'paid'
        assert res.external_uid == 'ical-uid-new-booking'
