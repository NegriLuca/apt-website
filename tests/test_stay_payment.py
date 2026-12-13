from datetime import date

import stripe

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
        source='airbnb',
        total_price=510.0,
        payment_status='unpaid',
        checkin_token='stay-token',
    )
    defaults.update(overrides)
    res = Reservation(**defaults)
    db.session.add(res)
    db.session.commit()
    return res


def _fake_session_create(created):
    def fake_create(**kwargs):
        created.update(kwargs)

        class _Session:
            url = 'https://stripe.test/checkout'

        return _Session()

    return fake_create


def _fake_retrieve(created, payment_intent='pi_test_123'):
    def fake_retrieve(_session_id):
        return {'metadata': created['metadata'], 'payment_intent': payment_intent}

    return fake_retrieve


class TestStayPaymentLink:
    def test_page_splits_all_in_total_and_offers_discount_or_deposit(self, app, client):
        with app.app_context():
            _make_reservation()

        resp = client.get('/pay/stay-token')
        html = resp.get_data(as_text=True)

        assert resp.status_code == 200
        assert '€450.00' in html
        assert '€60.00' in html
        assert '€510.00' in html
        assert '€484.50' in html
        assert '€153.00' in html
        assert '€357.00' in html
        assert 'Pay the full amount' not in html

    def test_discounted_checkout_and_success_marks_paid(self, app, client, monkeypatch):
        created = {}
        monkeypatch.setattr(stripe.checkout.Session, 'create', _fake_session_create(created))
        app.config['STRIPE_SECRET_KEY'] = 'sk_test_fake'

        with app.app_context():
            res = _make_reservation()
            rid = res.id

        resp = client.post('/pay/stay-token/checkout', data={'plan': 'discounted'})
        assert resp.status_code == 303
        assert created['line_items'][0]['price_data']['unit_amount'] == 48450
        assert created['metadata']['type'] == 'stay_payment'
        assert created['metadata']['plan'] == 'discounted'

        monkeypatch.setattr(stripe.checkout.Session, 'retrieve', _fake_retrieve(created))

        resp = client.get('/payment/stay-success?session_id=cs_test')
        assert resp.status_code == 302

        with app.app_context():
            res = db.session.get(Reservation, rid)
            assert res.payment_status == 'paid'
            assert res.amount_paid == 484.5

    def test_deposit_then_balance(self, app, client, monkeypatch):
        created = {}
        monkeypatch.setattr(stripe.checkout.Session, 'create', _fake_session_create(created))
        app.config['STRIPE_SECRET_KEY'] = 'sk_test_fake'

        with app.app_context():
            res = _make_reservation(checkin_token='deposit-token')
            rid = res.id

        resp = client.post('/pay/deposit-token/checkout', data={'plan': 'deposit'})
        assert resp.status_code == 303
        assert created['line_items'][0]['price_data']['unit_amount'] == 15300
        assert created['metadata']['plan'] == 'deposit'

        monkeypatch.setattr(stripe.checkout.Session, 'retrieve', _fake_retrieve(created, 'pi_deposit'))
        resp = client.get('/payment/stay-success?session_id=cs_deposit')
        assert resp.status_code == 302

        with app.app_context():
            res = db.session.get(Reservation, rid)
            assert res.payment_status == 'deposit_paid'
            assert res.amount_paid == 153.0
            assert res.total_price == 450.0

        page = client.get('/pay/deposit-token')
        html = page.get_data(as_text=True)
        assert 'Pay remaining balance' in html
        assert '€357.00' in html

        created.clear()
        resp = client.post('/pay/deposit-token/checkout', data={'plan': 'discounted'})
        assert resp.status_code == 303
        assert created['line_items'][0]['price_data']['unit_amount'] == 35700
        assert created['metadata']['plan'] == 'balance'

        monkeypatch.setattr(stripe.checkout.Session, 'retrieve', _fake_retrieve(created, 'pi_balance'))
        client.get('/payment/stay-success?session_id=cs_balance')

        with app.app_context():
            res = db.session.get(Reservation, rid)
            assert res.payment_status == 'paid'
            assert res.amount_paid == 510.0
            assert res.balance_payment_intent_id == 'pi_balance'
