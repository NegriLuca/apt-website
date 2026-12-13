from datetime import date

from app import db
from app.models import Reservation


def _make_reservation(**overrides):
    defaults = dict(
        guest_name='Test Guest',
        guest_email='guest@example.com',
        check_in=date(2026, 12, 26),
        check_out=date(2026, 12, 31),
        num_guests=2,
        num_adults=2,
        num_children=0,
        status='confirmed',
        source='direct',
        total_price=450.0,
        payment_status='unpaid',
        checkin_token='stay-token',
    )
    defaults.update(overrides)
    res = Reservation(**defaults)
    db.session.add(res)
    db.session.commit()
    return res


class TestStayPaymentLink:
    def test_page_shows_full_and_discounted_totals(self, app, client):
        with app.app_context():
            _make_reservation()

        resp = client.get('/pay/stay-token')
        html = resp.get_data(as_text=True)

        assert resp.status_code == 200
        assert '€450.00' in html
        assert '€60.00' in html
        assert '€510.00' in html
        assert '€484.50' in html

    def test_discounted_checkout_and_success_marks_paid(self, app, client, monkeypatch):
        import stripe

        created = {}

        def fake_create(**kwargs):
            created.update(kwargs)

            class _Session:
                url = 'https://stripe.test/checkout'

            return _Session()

        monkeypatch.setattr(stripe.checkout.Session, 'create', fake_create)
        app.config['STRIPE_SECRET_KEY'] = 'sk_test_fake'

        with app.app_context():
            res = _make_reservation()
            rid = res.id

        resp = client.post('/pay/stay-token/checkout', data={'plan': 'discounted'})
        assert resp.status_code == 303
        assert created['line_items'][0]['price_data']['unit_amount'] == 48450
        assert created['metadata']['type'] == 'stay_payment'
        assert created['metadata']['plan'] == 'discounted'

        def fake_retrieve(_session_id):
            return {'metadata': created['metadata'], 'payment_intent': 'pi_test_123'}

        monkeypatch.setattr(stripe.checkout.Session, 'retrieve', fake_retrieve)

        resp = client.get('/payment/stay-success?session_id=cs_test')
        assert resp.status_code == 302

        with app.app_context():
            res = db.session.get(Reservation, rid)
            assert res.payment_status == 'paid'
            assert res.amount_paid == 484.5

    def test_full_amount_checkout(self, app, client, monkeypatch):
        import stripe

        created = {}

        def fake_create(**kwargs):
            created.update(kwargs)

            class _Session:
                url = 'https://stripe.test/checkout'

            return _Session()

        monkeypatch.setattr(stripe.checkout.Session, 'create', fake_create)
        app.config['STRIPE_SECRET_KEY'] = 'sk_test_fake'

        with app.app_context():
            _make_reservation(checkin_token='full-token')

        resp = client.post('/pay/full-token/checkout', data={'plan': 'full'})
        assert resp.status_code == 303
        assert created['line_items'][0]['price_data']['unit_amount'] == 51000
        assert created['metadata']['plan'] == 'full'
