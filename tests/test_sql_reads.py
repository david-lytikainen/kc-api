import asyncio
from io import BytesIO
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from fastapi import BackgroundTasks, HTTPException, UploadFile
import jwt
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import Headers

from app import main, routes
from app.dto import CategoryCreateRequest, CategoryUpdateRequest, CheckoutConfirmRequest, CommissionCommentRequest, GalleryCheckoutRequest, GalleryInquiryRequest, GalleryReorderRequest, QuoteRequest, ReviewRequest, StatusUpdateRequest
from app.models import Base, CommissionCategory, CommissionRequest, GalleryOrder
from app.reads import read_all, read_one, refresh


class SqlReadTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        self.reads = []
        event.listen(self.engine, 'before_cursor_execute', self.capture_read)
        for target, value in [(routes, self.sessions), (main, self.sessions)]:
            patcher = patch.object(target, 'SessionLocal', value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name, value in [('send_plain_email', Mock(return_value=True)), ('AWS_REGION', 'test'), ('S3_BUCKET', 'test'), ('get_s3_client', Mock(return_value=Mock(generate_presigned_url=lambda *a, **k: 'https://example.com/image'))), ('STRIPE_SECRET_KEY', 'test'), ('create_review_reward', Mock())]:
            patcher = patch.object(routes, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.auth = 'Bearer ' + jwt.encode({'sub': 'admin'}, routes.JWT_SECRET, algorithm='HS256')
        main.sync_bootstrap_lookup_tables()
        main.sync_bootstrap_lookup_tables()

    def capture_read(self, connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().lower().startswith('select'):
            self.reads.append(statement)

    def tearDown(self):
        self.engine.dispose()
        self.assertTrue(self.reads)
        for statement in self.reads:
            self.assertEqual(statement, statement.lower(), statement)

    def upload(self, name):
        return UploadFile(BytesIO(b'image fixture'), filename=name, headers=Headers({'content-type': 'image/png'}))

    def gallery(self):
        return routes.create_gallery_item(title='Blue Sky', description='Mixed CASE', price_amount='25', files=[self.upload('First.png'), self.upload('Second.png')], authorization=self.auth)

    def test_categories_bind_values_and_preserve_case(self):
        category = routes.create_category(CategoryCreateRequest(name="Portraits' OR 1=1 --"), self.auth)
        other = routes.create_category(CategoryCreateRequest(name='Oil Paint'), self.auth)
        self.assertEqual(len(routes.list_public_categories()), 2)
        with self.assertRaises(HTTPException) as duplicate:
            routes.create_category(CategoryCreateRequest(name='oil paint'), self.auth)
        self.assertEqual(duplicate.exception.status_code, 400)
        renamed = routes.update_category(category.id, CategoryUpdateRequest(name='Portraits', is_archived=True), self.auth)
        self.assertEqual(renamed.name, 'Portraits')
        self.assertEqual([item.id for item in routes.list_public_categories()], [other.id])
        self.assertEqual(len(routes.list_admin_categories(self.auth)), 2)
        with self.sessions() as session:
            self.assertEqual(read_all(session, CommissionCategory, 'select * from commission_categories where id in :ids', {'ids': []}), [])
            self.assertEqual(len(read_all(session, CommissionCategory, 'select * from commission_categories where id in :ids', {'ids': [category.id, other.id]})), 2)
            self.assertIsNone(read_one(session, CommissionCategory, 'select * from commission_categories where name = :name', {'name': "' OR 1=1 --"}))

    def test_gallery_images_reorder_replace_and_archive(self):
        item = self.gallery()
        self.assertEqual(item.title, 'Blue Sky')
        image_ids = [image.id for image in item.images]
        updated = routes.update_gallery_item(item.id, 'Blue Sky', 'Mixed CASE', '25', None, image_ids[::-1], [], self.auth)
        self.assertEqual([image.id for image in updated.images], image_ids[::-1])
        self.assertIn('Second.png', updated.s3_key)
        updated = routes.update_gallery_item(item.id, 'New Title', 'Still Mixed', '', None, None, [self.upload('Replacement.png')], self.auth)
        self.assertEqual(len(updated.images), 1)
        self.assertIsNone(updated.price_cents)
        self.assertEqual(routes.get_gallery_item(item.id).title, 'New Title')
        self.assertEqual(len(routes.list_gallery_items()), 1)
        self.assertEqual(len(routes.list_admin_gallery_items(self.auth)), 1)
        routes.reorder_gallery_items(GalleryReorderRequest(ordered_ids=[item.id]), self.auth)
        routes.reorder_gallery_items(GalleryReorderRequest(ordered_ids=[]), self.auth)
        with self.sessions() as session:
            self.assertEqual(session.scalar(text('select count(*) from gallery_item_images')), 1)
        second = self.gallery()
        routes.update_gallery_item(item.id, 'New Title', 'Still Mixed', '', False, None, [], self.auth)
        self.assertEqual([row.id for row in routes.list_gallery_items()], [second.id])
        admin_items = routes.list_admin_gallery_items(self.auth)
        self.assertEqual([row.id for row in admin_items], [second.id, item.id])
        self.assertFalse(admin_items[-1].is_published)
        with self.assertRaises(HTTPException) as archived:
            routes.get_gallery_item(item.id)
        self.assertEqual(archived.exception.status_code, 404)
        restored = routes.update_gallery_item(item.id, 'New Title', 'Still Mixed', '', True, None, [], self.auth)
        self.assertTrue(restored.is_published)
        self.assertEqual(len(restored.images), 1)
        self.assertEqual(len(routes.list_gallery_items()), 2)

    def comments(self, number):
        customer = routes.create_comment(number, CommissionCommentRequest(body='Customer CASE'), BackgroundTasks(), None)
        admin = routes.create_comment(number, CommissionCommentRequest(body='Admin CASE'), BackgroundTasks(), self.auth)
        self.assertEqual(customer.author_role, 'customer')
        self.assertEqual(admin.author_role, 'admin')
        with self.assertRaises(HTTPException) as forbidden:
            routes.update_comment(number, customer.id, CommissionCommentRequest(body='No'), self.auth)
        self.assertEqual(forbidden.exception.status_code, 403)
        with self.assertRaises(HTTPException) as older_comment:
            routes.update_comment(number, customer.id, CommissionCommentRequest(body='No'), None)
        self.assertEqual(older_comment.exception.status_code, 409)
        with self.assertRaises(HTTPException) as forbidden_delete:
            routes.delete_comment(number, admin.id, None)
        self.assertEqual(forbidden_delete.exception.status_code, 403)
        with self.assertRaises(HTTPException) as older_delete:
            routes.delete_comment(number, customer.id, None)
        self.assertEqual(older_delete.exception.status_code, 409)
        updated = routes.update_comment(number, admin.id, CommissionCommentRequest(body='Edited Admin CASE'), self.auth)
        self.assertEqual(updated.body, 'Edited Admin CASE')
        kind = routes.get_order(number, None).order_kind
        routes.update_comment_email_status(kind, customer.id, None, 'Test error')
        self.assertEqual(routes.get_order(number, None).comments[-2].email_error, 'Test error')
        routes.delete_comment(number, admin.id, self.auth)
        updated = routes.update_comment(number, customer.id, CommissionCommentRequest(body='Edited CASE'), None)
        self.assertEqual(updated.body, 'Edited CASE')
        self.assertEqual(routes.get_order(number, None).comments[-1].body, 'Edited CASE')

    def test_admin_payment_notification_sends_once_across_confirmation_paths(self):
        admin_email = 'admin@example.com'
        customer_email = 'buyer@example.com'
        cases = [
            ('commission', '123449', 'webhook', 'Another Commission Buyer'),
            ('commission', '123450', 'browser', 'Commission Buyer'),
            ('gallery', '123451', 'webhook', 'Gallery Buyer'),
            ('gallery', '123452', 'recovery', 'Another Gallery Buyer'),
        ]
        for kind, legacy_number, first_path, customer_name in cases:
            with self.subTest(kind=kind, first_path=first_path):
                number = f'KC-000{legacy_number}'
                checkout_id = f'cs_{number}'
                with self.sessions() as session:
                    status_id = routes.get_status_by_name(session, routes.STATUS_PAYMENT).id
                    if kind == 'commission':
                        order = CommissionRequest(
                            order_number=number, customer_name=customer_name, customer_email=customer_email,
                            customer_phone='', instructions='', medium='', size='',
                            status_id=status_id, quote_amount_cents=2500,
                        )
                    else:
                        order = GalleryOrder(
                            order_number=number, item_title='Artwork', item_image_url='', amount_cents=2500,
                            customer_name='Customer', customer_email='', stripe_checkout_session_id=checkout_id,
                            status_id=status_id,
                        )
                    session.add(order)
                    session.commit()

                checkout = routes.stripe.checkout.Session.construct_from({
                    'id': checkout_id,
                    'payment_status': 'paid',
                    'metadata': {'order_number': legacy_number, 'order_kind': kind},
                    'customer_details': {'name': customer_name, 'email': customer_email},
                }, None)
                stripe_event = {'type': 'checkout.session.completed', 'data': {'object': checkout}}
                request = Mock(body=AsyncMock(return_value=b'{}'))
                confirmation = CheckoutConfirmRequest(checkout_session_id=checkout_id)
                routes.send_plain_email.reset_mock()
                with (
                    patch.object(routes, 'ADMIN_EMAIL', admin_email),
                    patch.object(routes, 'STRIPE_WEBHOOK_SECRET', 'whsec_test'),
                    patch.object(routes.stripe.checkout.Session, 'retrieve', return_value=checkout),
                    patch.object(routes.stripe.Webhook, 'construct_event', return_value=stripe_event),
                ):
                    if first_path == 'browser':
                        routes.confirm_checkout(legacy_number, confirmation)
                    elif first_path == 'recovery':
                        with self.sessions() as session, self.assertRaises(HTTPException) as sold:
                            routes.settle_previous_gallery_checkout(session, checkout_id, checkout)
                        self.assertEqual(sold.exception.status_code, 409)

                    asyncio.run(routes.stripe_webhook(request, 'test-signature'))
                    asyncio.run(routes.stripe_webhook(request, 'test-signature'))
                    confirmed = routes.confirm_checkout(number, confirmation)

                self.assertEqual(confirmed.status, 'In Progress' if kind == 'commission' else 'Ordered')
                self.assertEqual(routes.get_order(legacy_number, None).order_number, number)
                recipients = [call.args[0] for call in routes.send_plain_email.call_args_list]
                self.assertEqual(recipients, [admin_email] if kind == 'commission' else [admin_email, customer_email])
                _, subject, body = routes.send_plain_email.call_args_list[0].args
                self.assertIn(f'{kind} order {number}', subject)
                self.assertIn(f'{customer_name} has paid', body)
                self.assertIn(f'/order/{number}', body)

    def test_new_order_numbers_use_nine_digits_and_skip_existing_numbers(self):
        with self.sessions() as session:
            session.add(GalleryOrder(
                order_number='KC-100000000', item_title='Artwork', item_image_url='', amount_cents=2500,
                customer_name='Customer', customer_email='', stripe_checkout_session_id='cs_existing',
            ))
            session.commit()
            with patch.object(routes.secrets, 'randbelow', side_effect=[0, 1]):
                self.assertEqual(routes.generate_order_number(session), 'KC-100000001')

    def test_gallery_checkout_resumes_only_the_shoppers_open_session(self):
        item = self.gallery()
        inquiry = routes.create_gallery_inquiry(item.id, GalleryInquiryRequest(customer_email='buyer@example.com', body='Question'))
        buyer = GalleryCheckoutRequest.model_validate({'resumeToken': str(uuid4())})
        other_buyer = GalleryCheckoutRequest(resume_token=uuid4())
        checkouts = {}

        def create_checkout(**payload):
            checkout_id = f'cs_{len(checkouts) + 1}'
            checkout = routes.stripe.checkout.Session.construct_from({
                'id': checkout_id, 'url': f'https://checkout.stripe.com/{checkout_id}',
                'status': 'open', 'payment_status': 'unpaid', 'metadata': payload['metadata'],
            }, None)
            checkouts[checkout_id] = checkout
            return checkout

        def sqlite_read(session, model, sql, parameters=None):
            return read_one(session, model, sql.removesuffix(' for update'), parameters)

        with (
            patch.object(routes, 'read_one', side_effect=sqlite_read),
            patch.object(routes.stripe.checkout.Session, 'create', side_effect=create_checkout) as create,
            patch.object(routes.stripe.checkout.Session, 'retrieve', side_effect=checkouts.__getitem__),
            patch.object(routes.stripe.checkout.Session, 'expire') as expire,
        ):
            original = routes.create_gallery_checkout(item.id, buyer)
            self.assertEqual(routes.create_gallery_checkout(item.id, buyer), original)
            for retry in (
                lambda: routes.create_gallery_checkout(item.id, other_buyer),
                lambda: routes.create_gallery_checkout(item.id),
                lambda: routes.create_gallery_inquiry_checkout(inquiry.order_number, buyer),
            ):
                with self.assertRaises(HTTPException) as reserved:
                    retry()
                self.assertEqual(reserved.exception.status_code, 409)
            create.assert_called_once()
            expire.assert_not_called()

            checkouts['cs_1'].status = 'complete'
            with self.assertRaises(HTTPException) as processing:
                routes.create_gallery_checkout(item.id, buyer)
            self.assertIn('still processing', processing.exception.detail)
            create.assert_called_once()

            checkouts['cs_1'].status = 'expired'
            replacement = routes.create_gallery_inquiry_checkout(inquiry.order_number, buyer)
            self.assertNotEqual(replacement, original)
            self.assertEqual(routes.create_gallery_inquiry_checkout(inquiry.order_number, buyer), replacement)
            self.assertEqual(create.call_count, 2)
            expire.assert_not_called()

            checkouts['cs_2'].status = 'complete'
            checkouts['cs_2'].payment_status = 'paid'
            with self.assertRaises(HTTPException) as sold:
                routes.create_gallery_inquiry_checkout(inquiry.order_number, buyer)
            self.assertIn('just been sold', sold.exception.detail)
            self.assertTrue(routes.get_gallery_item(item.id).is_sold)
            self.assertEqual(create.call_count, 2)

    def test_commission_status_comments_review_and_admin_list(self):
        category = routes.create_category(CategoryCreateRequest(name='Portrait'), self.auth)
        order = asyncio.run(routes.create_commission_request('Mixed Name', 'buyer@example.com', '1234567890', category.id, '', 'Keep My CASE', 'Oil', 'Large', [self.upload('Reference.png')]))
        number = order.order_number
        self.assertEqual(order.status, 'submitted')
        self.assertEqual(order.instructions, 'Keep My CASE')
        self.assertEqual(len(order.files), 1)
        self.comments(number)
        quoted = routes.set_order_quote(number, QuoteRequest(quote_amount='123.45'), self.auth)
        self.assertEqual((quoted.status, quoted.quote_amount_cents), ('quoted', 12345))
        self.assertEqual(routes.decline_order(number).status, 'declined')
        for status in ['accepted', 'in_progress', 'shipped', 'delivered']:
            self.assertEqual(routes.update_order_status(number, StatusUpdateRequest(status=status), self.auth).status, status)
        review = routes.submit_order_review(number, ReviewRequest(rating=5, body='Great CASE'))
        self.assertEqual(review.review.body, 'Great CASE')
        self.assertFalse(review.review_discount_eligible)
        summary = routes.list_admin_orders(1, 10, self.auth)
        self.assertEqual(summary.total, 1)
        self.assertEqual(summary.items[0].status, 'delivered')

    def test_gallery_inquiry_paid_order_and_reward_lookup(self):
        item = self.gallery()
        inquiry = routes.create_gallery_inquiry(item.id, GalleryInquiryRequest(customer_email='buyer@example.com', body='First Question'))
        self.comments(inquiry.order_number)
        with self.sessions() as session:
            order = GalleryOrder(order_number='KC-000123456', gallery_item_id=item.id, item_title=item.title, item_image_url='https://example.com/image', amount_cents=2500, customer_name='Customer', customer_email='', stripe_checkout_session_id='cs_test')
            session.add(order)
            session.commit()
            refresh(session, order)
            self.assertIsNone(order.status)
            routes.mark_gallery_order_paid(session, order, {'customer_details': {'name': 'Mixed Buyer', 'email': 'buyer@example.com'}, 'shipping_details': {'name': 'Mixed Buyer', 'address': {'city': 'New York'}}})
            session.commit()
            refresh(session, order)
            self.assertEqual(order.status.name, 'accepted')
        self.assertTrue(routes.get_gallery_item(item.id).is_sold)
        self.assertIsNone(routes.get_gallery_item(item.id).price_cents)
        self.comments('123456')
        delivered = routes.update_order_status('123456', StatusUpdateRequest(status='delivered'), self.auth)
        self.assertEqual(delivered.shipping_city, 'New York')
        review = routes.submit_order_review('123456', ReviewRequest(rating=4, body='Lovely CASE'))
        self.assertEqual(review.review.rating, 4)
        with self.sessions() as session:
            reward = routes.get_review_for_order(session, 'KC-000123456')
            reward.stripe_promotion_code_id = 'Promo_Mixed'
            session.commit()
            self.assertTrue(routes.mark_review_discount_redeemed(session, 'Promo_Mixed', inquiry.order_number))
            session.commit()
            self.assertFalse(routes.mark_review_discount_redeemed(session, 'Promo_Mixed', inquiry.order_number))
            self.assertFalse(routes.review_discount_eligible(session, 'buyer@example.com'))
        summaries = routes.list_admin_orders(1, 1, self.auth)
        self.assertEqual((summaries.total, len(summaries.items)), (2, 1))
        self.assertEqual(summaries.items[0].order_number, 'KC-000123456')


if __name__ == '__main__':
    unittest.main()
