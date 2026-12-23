import asyncio
from datetime import datetime
from io import BytesIO
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from fastapi import BackgroundTasks, HTTPException, UploadFile
import jwt
from PIL import Image
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from starlette.datastructures import Headers

from app import main, routes
from app.dto import CategoryCreateRequest, CategoryUpdateRequest, CheckoutConfirmRequest, CommissionCommentRequest, GalleryCheckoutRequest, GalleryInquiryRequest, GalleryReorderRequest, QuoteRequest, ReviewRequest, StatusUpdateRequest
from app.models import Base, CommissionCategory, CommissionFile, CommissionRequest, CustomerReview, GalleryInquiry, GalleryInquiryComment, GalleryItem, GalleryOrder
from app.reads import read_all, read_one


class SqlReadTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine('sqlite://')
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, autoflush=False, expire_on_commit=False)
        self.reads = []
        self.tasks = BackgroundTasks()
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

    def deliver(self):
        for task in self.tasks.tasks:
            self.assertTrue(all(isinstance(value, (str, int, bool, type(None))) for value in (*task.args, *task.kwargs.values())))
            task.func(*task.args, **task.kwargs)
        self.tasks.tasks.clear()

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
        self.assertNotIn('s3Key', updated.model_dump(by_alias=True))
        with self.sessions() as session:
            self.assertIn('Second.png', session.scalar(text('select s3_key from gallery_items where id = :id'), {'id': item.id}))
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
        customer = routes.create_comment(number, CommissionCommentRequest(body='Customer CASE'), self.tasks, None)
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
        with patch.object(routes, 'send_plain_email', side_effect=TimeoutError), self.assertLogs(routes.logger, 'WARNING'):
            self.deliver()
        self.assertEqual(routes.list_order_comments(number)[-2].email_error, 'Email failed to send.')
        routes.delete_comment(number, admin.id, self.auth)
        updated = routes.update_comment(number, customer.id, CommissionCommentRequest(body='Edited CASE'), None)
        self.assertEqual(updated.body, 'Edited CASE')
        self.assertEqual(routes.list_order_comments(number)[-1].body, 'Edited CASE')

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

                if kind == 'commission':
                    checkout_page = Mock(url='https://checkout.stripe.com/test')
                    with patch.object(routes.stripe.checkout.Session, 'create', return_value=checkout_page) as create:
                        self.assertEqual(routes.create_order_checkout(number), {'url': checkout_page.url})
                    self.assertEqual(create.call_args.kwargs['shipping_address_collection']['allowed_countries'], ['US', 'CA', 'GB', 'AU', 'NZ'])

                address = {'line1': '10 Test St', 'line2': 'Apt 2', 'city': 'New York', 'state': 'NY', 'postal_code': '10001', 'country': 'US'}
                checkout = routes.stripe.checkout.Session.construct_from({
                    'id': checkout_id,
                    'payment_status': 'unpaid',
                    'metadata': {'order_number': legacy_number, 'order_kind': kind},
                    'customer_details': {'name': customer_name, 'email': customer_email},
                    'collected_information': {'shipping_details': {'name': 'Shipping Recipient', 'address': address}},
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
                    with self.assertRaises(HTTPException) as unpaid:
                        routes.confirm_checkout(number, confirmation, self.tasks)
                    self.assertEqual(unpaid.exception.status_code, 400)
                    asyncio.run(routes.stripe_webhook(request, self.tasks, 'test-signature'))
                    self.assertIsNone(routes.get_order(number, self.auth).shipping_line1)

                    checkout.payment_status = 'paid'
                    if first_path == 'browser':
                        routes.confirm_checkout(legacy_number, confirmation, self.tasks)
                    elif first_path == 'recovery':
                        with self.sessions() as session:
                            sold = routes.settle_previous_gallery_checkout(session, checkout, self.tasks)
                        self.assertEqual(sold.status_code, 409)
                        self.assertIs(sold.background, self.tasks)

                    asyncio.run(routes.stripe_webhook(request, self.tasks, 'test-signature'))
                    asyncio.run(routes.stripe_webhook(request, self.tasks, 'test-signature'))
                    confirmed = routes.confirm_checkout(number, confirmation, self.tasks)

                routes.send_plain_email.assert_not_called()
                self.deliver()
                self.assertEqual(confirmed.status, 'In Progress' if kind == 'commission' else 'Ordered')
                public_order = routes.get_order(legacy_number, None)
                self.assertEqual(public_order.order_number, number)
                expected_shipping = {'shipping_name': 'Shipping Recipient', **{f'shipping_{key}': value for key, value in address.items()}}
                self.assertEqual(routes.get_order(number, self.auth).model_dump(include=set(expected_shipping)), expected_shipping)
                for public_response in (public_order, confirmed):
                    self.assertTrue(all(getattr(public_response, field) is None for field in expected_shipping))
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
        inquiry = routes.create_gallery_inquiry(item.id, GalleryInquiryRequest(customer_email='buyer@example.com', body='Question'), self.tasks)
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

        with (
            patch.object(routes.stripe.checkout.Session, 'create', side_effect=create_checkout) as create,
            patch.object(routes.stripe.checkout.Session, 'retrieve', side_effect=checkouts.__getitem__),
            patch.object(routes.stripe.checkout.Session, 'expire') as expire,
        ):
            original = routes.create_gallery_checkout(item.id, self.tasks, buyer)
            self.assertEqual(routes.create_gallery_checkout(item.id, self.tasks, buyer), original)
            for retry in (
                lambda: routes.create_gallery_checkout(item.id, self.tasks, other_buyer),
                lambda: routes.create_gallery_checkout(item.id, self.tasks),
                lambda: routes.create_gallery_inquiry_checkout(inquiry.order_number, self.tasks, buyer),
            ):
                with self.assertRaises(HTTPException) as reserved:
                    retry()
                self.assertEqual(reserved.exception.status_code, 409)
            create.assert_called_once()
            expire.assert_not_called()

            checkouts['cs_1'].status = 'complete'
            with self.assertRaises(HTTPException) as processing:
                routes.create_gallery_checkout(item.id, self.tasks, buyer)
            self.assertIn('still processing', processing.exception.detail)
            create.assert_called_once()

            checkouts['cs_1'].status = 'expired'
            replacement = routes.create_gallery_inquiry_checkout(inquiry.order_number, self.tasks, buyer)
            self.assertNotEqual(replacement, original)
            self.assertEqual(routes.create_gallery_inquiry_checkout(inquiry.order_number, self.tasks, buyer), replacement)
            self.assertEqual(create.call_count, 2)
            expire.assert_not_called()

            checkouts['cs_2'].status = 'complete'
            checkouts['cs_2'].payment_status = 'paid'
            sold = routes.create_gallery_inquiry_checkout(inquiry.order_number, self.tasks, buyer)
            self.assertEqual(sold.status_code, 409)
            self.assertIn(b'just been sold', sold.body)
            self.assertIs(sold.background, self.tasks)
            self.assertTrue(routes.get_gallery_item(item.id).is_sold)
            self.assertEqual(create.call_count, 2)

    def test_commission_status_comments_review_and_admin_list(self):
        category = routes.create_category(CategoryCreateRequest(name='Portrait'), self.auth)
        receipt = routes.create_commission_request(self.tasks, 'Mixed Name', 'buyer@example.com', '1234567890', category.id, '', 'Keep My CASE', 'Oil', 'Large', [self.upload('Reference.png')])
        number = receipt.order_number
        self.assertEqual(receipt.model_dump(), {'order_number': number})
        routes.send_plain_email.assert_not_called()
        self.deliver()
        self.assertEqual([call.args[0] for call in routes.send_plain_email.call_args_list], ['buyer@example.com', routes.ADMIN_EMAIL])
        order = routes.get_order(number, None)
        self.assertEqual(order.status, 'Submitted')
        self.assertEqual(order.instructions, 'Keep My CASE')
        self.assertEqual(len(order.files), 1)
        self.comments(number)
        quoted = routes.set_order_quote(number, QuoteRequest(quote_amount='123.45'), self.tasks, self.auth)
        self.assertEqual((quoted.status, quoted.quote_amount_cents), ('Payment', 12345))
        with self.assertRaises(HTTPException):
            routes.update_order_status(number, StatusUpdateRequest(status='Shipped', tracking_link='https://example.com/track'), self.tasks, self.auth)
        checkout = routes.stripe.checkout.Session.construct_from({'id': 'cs_commission', 'payment_status': 'paid', 'metadata': {'order_number': number, 'order_kind': 'commission'}}, None)
        with patch.object(routes.stripe.checkout.Session, 'retrieve', return_value=checkout):
            paid = routes.confirm_checkout(number, CheckoutConfirmRequest(checkout_session_id=checkout['id']), self.tasks)
        self.assertEqual(paid.status, 'In Progress')
        self.reads.clear()
        for status in ['Shipped', 'Delivered']:
            result = routes.update_order_status(number, StatusUpdateRequest(status=status, tracking_link='https://example.com/track'), self.tasks, self.auth)
            self.assertEqual(result.status, status)
            self.assertEqual(set(result.model_dump()), {'status', 'tracking_link', 'updated_at'})
        review = routes.submit_order_review(number, ReviewRequest(rating=5, body='Great CASE'), self.tasks)
        self.assertEqual(review.body, 'Great CASE')
        self.assertFalse(any('comments' in query or 'files' in query or 'images' in query for query in self.reads))
        self.deliver()
        self.assertIn('Great CASE', routes.send_plain_email.call_args.args[2])
        self.assertEqual(routes.get_order(number, self.auth).review, review)
        summary = routes.list_admin_orders(1, 6, self.auth)
        self.assertEqual(summary.total, 1)
        self.assertEqual(summary.items[0].status, 'Delivered')
        admin_review = routes.list_admin_reviews(1, 10, self.auth).items[0]
        for record in (review, admin_review, summary.items[0]):
            self.assertTrue(record.model_dump(mode='json', by_alias=True)['createdAt'].endswith('Z'))
        self.assertEqual(admin_review.created_at, review.created_at)
        offset_review = type(review).model_validate({**review.model_dump(), 'created_at': '2026-12-22T16:35:00-05:00'})
        self.assertEqual(offset_review.model_dump(mode='json', by_alias=True)['createdAt'], '2026-12-22T21:35:00Z')

    def test_commission_checkout_retries_without_expired_review_coupon(self):
        category = routes.create_category(CategoryCreateRequest(name='Portrait'), self.auth)
        receipt = routes.create_commission_request(self.tasks, 'Buyer', 'buyer@example.com', '1234567890', category.id, '', 'Portrait', 'Oil', 'Large', [])
        number = receipt.order_number
        routes.set_order_quote(number, QuoteRequest(quote_amount='123.45'), self.tasks, self.auth)
        checkout = routes.stripe.checkout.Session.construct_from({'url': 'https://checkout.stripe.com/cs_test'}, None)
        expired = routes.stripe.InvalidRequestError('Coupon test is expired and cannot be applied.', param=None)
        with patch.object(routes, 'available_review_promotion_code', return_value='promo_review'), patch.object(routes.stripe.checkout.Session, 'create', side_effect=[expired, checkout]) as create:
            self.assertEqual(routes.create_order_checkout(number), {'url': checkout.url})
        discounted, fallback = [call.kwargs for call in create.call_args_list]
        self.assertEqual(discounted.pop('discounts'), [{'promotion_code': 'promo_review'}])
        self.assertTrue(fallback.pop('allow_promotion_codes'))
        self.assertEqual(fallback, discounted)

    def test_paid_checkout_consumes_review_reward_for_all_purchase_types(self):
        for index, kind in enumerate(('gallery', 'gallery_inquiry', 'commission')):
            with self.subTest(kind=kind):
                email = f'{kind}@example.com'
                promotion_code = f'promo_{kind}'
                checkout = routes.stripe.checkout.Session.construct_from({'id': f'cs_{kind}', 'url': 'https://checkout.stripe.com/cs_test'}, None)
                with self.sessions() as session:
                    session.add(CustomerReview(order_number=f'KC-10000000{index}', order_kind=kind, customer_email=email, rating=5, body='Great', discount_awarded=True, stripe_promotion_code_id=promotion_code))
                    session.commit()

                with patch.object(routes.stripe.checkout.Session, 'create', return_value=checkout) as create:
                    if kind == 'gallery':
                        routes.create_gallery_checkout(self.gallery().id, self.tasks)
                        self.assertTrue(create.call_args.kwargs['allow_promotion_codes'])
                    elif kind == 'gallery_inquiry':
                        inquiry = routes.create_gallery_inquiry(self.gallery().id, GalleryInquiryRequest(customer_email=email, body='Interested'), self.tasks)
                        routes.create_gallery_inquiry_checkout(inquiry.order_number, self.tasks)
                    else:
                        category = routes.create_category(CategoryCreateRequest(name='Portrait'), self.auth)
                        order = routes.create_commission_request(self.tasks, 'Buyer', email, '1234567890', category.id, '', 'Portrait', 'Oil', 'Large', [])
                        routes.set_order_quote(order.order_number, QuoteRequest(quote_amount='25'), self.tasks, self.auth)
                        routes.create_order_checkout(order.order_number)
                    if kind != 'gallery':
                        self.assertEqual(create.call_args.kwargs['discounts'], [{'promotion_code': promotion_code}])

                checkout.metadata = create.call_args.kwargs['metadata']
                checkout.amount_subtotal = 2500
                checkout.customer_details = {'email': email}
                checkout.payment_status = 'paid'
                checkout.total_details = {'amount_discount': 250, 'breakdown': None}
                expanded_checkout = routes.stripe.checkout.Session.construct_from(dict(checkout), None)
                expanded_checkout.total_details = {'amount_discount': 250, 'breakdown': {'discounts': [{'discount': {'promotion_code': {'id': promotion_code}}}]}}
                if kind != 'gallery':
                    checkout.discounts = [{'promotion_code': promotion_code}]
                event = {'type': 'checkout.session.completed', 'data': {'object': checkout}}
                number = checkout.metadata['order_number']
                self.tasks.tasks.clear()

                with (
                    patch.object(routes, 'STRIPE_WEBHOOK_SECRET', 'whsec_test'),
                    patch.object(routes.stripe.Webhook, 'construct_event', return_value=event),
                    patch.object(routes.stripe.checkout.Session, 'retrieve', side_effect=lambda _, **kwargs: expanded_checkout if kwargs else checkout) as retrieve,
                ):
                    confirmation = CheckoutConfirmRequest(checkout_session_id=checkout.id)
                    request = Mock(body=AsyncMock(return_value=b'{}'))
                    if kind == 'commission':
                        paid = routes.confirm_checkout(number, confirmation, self.tasks)
                    else:
                        asyncio.run(routes.stripe_webhook(request, self.tasks, 'test-signature'))
                        paid = routes.get_order(number, None)
                    self.assertEqual(paid.applied_review_discount_cents, 250)
                    if kind == 'gallery':
                        retrieve.assert_called_once_with(checkout.id, expand=['total_details.breakdown'])
                    with self.sessions() as session:
                        self.assertIsNone(routes.available_review_promotion_code(session, email))
                        self.assertEqual(session.scalar(text('select discount_redeemed_order_number from customer_reviews where customer_email = :email'), {'email': email}), number)
                        # Simulate a payment recorded by the old code without its reward redemption.
                        session.execute(text('update customer_reviews set discount_redeemed_at = null, discount_redeemed_order_number = null where customer_email = :email'), {'email': email})
                        session.commit()

                    scheduled_emails = len(self.tasks.tasks)
                    routes.confirm_checkout(number, confirmation, self.tasks)
                    asyncio.run(routes.stripe_webhook(request, self.tasks, 'test-signature'))
                    self.assertEqual(len(self.tasks.tasks), scheduled_emails)
                with self.sessions() as session:
                    self.assertIsNone(routes.available_review_promotion_code(session, email))

    def test_sold_to_another_buyer_only_on_unpaid_inquiry(self):
        item = self.gallery()
        inquiries = [routes.create_gallery_inquiry(item.id, GalleryInquiryRequest(customer_email=f"buyer{i}@example.com", body="Interested"), self.tasks) for i in range(2)]
        self.assertFalse(routes.get_order(inquiries[1].order_number, None).purchased_by_another_buyer)
        checkout = {"id": "cs_winner", "amount_total": 2500}
        with self.sessions() as session:
            winner = routes.get_order_record(session, inquiries[0].order_number)
            routes.complete_gallery_payment(session, winner, checkout, self.tasks)
        self.assertFalse(routes.get_order(inquiries[0].order_number, None).purchased_by_another_buyer)
        for token in (None, self.auth):
            other = routes.get_order(inquiries[1].order_number, token)
            self.assertTrue(other.purchased_by_another_buyer)
            self.assertEqual(other.order_kind, "gallery_inquiry")
            self.assertNotIn("buyer0@", other.model_dump_json())
        with self.assertRaises(HTTPException) as sold:
            routes.create_gallery_inquiry_checkout(other.order_number, self.tasks)
        self.assertEqual(sold.exception.status_code, 409)

    def test_mixed_order_pages_filter_unpaid_and_break_ties_in_sql(self):
        with self.sessions.begin() as session:
            submitted = routes.get_status_by_name(session, routes.STATUS_SUBMITTED).id
            inquiry = routes.get_status_by_name(session, routes.STATUS_INQUIRY).id
            ordered = routes.get_status_by_name(session, routes.STATUS_ORDERED).id
            created = datetime(2025, 1, 1)
            for i in range(15):
                fields = dict(order_number=f"KC-{i:09d}", customer_name="Customer", customer_email="c@example.com", created_at=created)
                if i % 3 == 0:
                    session.add(CommissionRequest(**fields, customer_phone="", instructions="", medium="", size="", custom_category_name="Landscape", status_id=submitted))
                elif i % 3 == 1:
                    session.add(GalleryInquiry(**fields, item_title="Question", item_image_url="", status_id=ordered if i == 1 else inquiry, is_paid=i == 1))
                else:
                    session.add(GalleryOrder(**fields, item_title="Art", item_image_url="", amount_cents=1900, stripe_checkout_session_id=f"cs_{i}", is_paid=i != 2))
        numbers = []
        for page, size in enumerate([6, 6, 2, 0], 1):
            self.reads.clear()
            result = routes.list_admin_orders(page, 6, self.auth)
            self.assertEqual(len(self.reads), 2)
            self.assertIn("limit", self.reads[-1])
            self.assertIn("offset", self.reads[-1])
            self.assertEqual((result.total, len(result.items)), (14, size))
            numbers.extend(item.order_number for item in result.items)
            for item in result.items:
                if item.order_number == "KC-000000001":
                    self.assertEqual(item.order_kind, "gallery")
                if item.order_kind == "commission":
                    self.assertEqual(item.category_name, "Landscape")
        self.assertEqual(numbers, [f"KC-{i:09d}" for i in reversed(range(15)) if i != 2])

    def test_long_threads_are_separate_paged_and_batch_roles(self):
        number = routes.create_gallery_inquiry(self.gallery().id, GalleryInquiryRequest(customer_email="c@example.com", body="First"), self.tasks).order_number
        with self.sessions.begin() as session:
            inquiry = routes.get_order_record(session, number)
            roles = [routes.get_role_by_name(session, name).id for name in ("customer", "admin")]
            for i in range(100):
                session.add(GalleryInquiryComment(gallery_inquiry_id=inquiry.id, author_role_id=roles[i % 2], created_at=inquiry.created_at, body=f"Message {i}"))
        self.reads.clear()
        self.assertNotIn("comments", routes.get_order(number, None).model_dump())
        self.assertFalse(any("comments" in sql for sql in self.reads))
        self.reads.clear()
        page = routes.list_order_comments(number)
        self.assertEqual(len(page), 30)
        self.assertEqual(len(self.reads), 3)
        self.assertEqual(sum("from roles" in sql for sql in self.reads), 1)
        self.assertEqual(sum("from gallery_inquiry_comments" in sql for sql in self.reads), 1)
        page2 = routes.list_order_comments(number, before_id=page[0].id)
        self.assertEqual(len(page2), 30)
        ids = [comment.id for comment in page2 + page]
        self.assertEqual(len(set(ids)), 60)
        self.assertEqual(page2 + page, sorted(page2 + page, key=lambda item: (item.created_at, item.id)))
        self.assertEqual({row.author_role for row in page}, {"customer", "admin"})
        self.assertEqual(routes.list_order_comments(number, ids=[ids[0], ids[-1]]), [page2[0], page[-1]])

    def test_list_signs_only_ordered_covers_and_preserves_legacy_items(self):
        client = routes.get_s3_client()
        client.generate_presigned_url = Mock(side_effect=lambda method, Params, ExpiresIn: "https://example.com/" + Params["Key"])
        first, second = self.gallery(), self.gallery()
        with self.sessions.begin() as session:
            session.execute(text("update gallery_items set s3_key = :key where id = :id"), {"key": "stale", "id": first.id})
            legacy = GalleryItem(title="Old item", description="Legacy", image_url="", s3_key="gallery/full/legacy.avif", display_order=100)
            session.add(legacy)
        client.generate_presigned_url.reset_mock()
        self.reads.clear()
        summaries = routes.list_gallery_items()
        self.assertEqual(len(self.reads), 2)
        self.assertEqual([row.image_url for row in summaries], [first.images[0].image_url, second.images[0].image_url, "https://example.com/gallery/full/legacy.avif"])
        self.assertEqual(client.generate_presigned_url.call_count, 3)
        self.assertEqual(routes.get_gallery_cover(first.id), summaries[0])
        self.assertEqual(client.generate_presigned_url.call_count, 4)
        self.assertNotIn("images", summaries[0].model_dump())
        self.assertEqual(routes.get_gallery_item(legacy.id).images[0].id, 0)
        routes.set_gallery_publication(legacy.id, False, self.auth)
        with self.assertRaises(HTTPException):
            routes.get_gallery_item(legacy.id)
        with self.assertRaises(HTTPException):
            routes.get_gallery_cover(legacy.id)
        with self.assertRaises(HTTPException):
            routes.get_admin_gallery_item(legacy.id, None)
        self.assertFalse(routes.get_admin_gallery_item(legacy.id, self.auth).is_published)
        edited = routes.update_gallery_item(legacy.id, "Updated", "Description", "", None, [0], [], self.auth)
        self.assertEqual(edited.images[0].image_url, summaries[-1].image_url)

    def test_large_gallery_images_share_one_full_resolution_upload(self):
        client = routes.get_s3_client()
        client.generate_presigned_url = lambda method, Params, ExpiresIn: "https://example.com/" + Params["Key"]
        original = BytesIO()
        Image.new("RGB", (1600, 800), "blue").save(original, "PNG")
        original.seek(0)
        upload = UploadFile(original, filename="sky.png", headers=Headers({"content-type": "image/png"}))
        item = routes.create_gallery_item("Test", "Large image", "5", [upload], self.auth)
        objects = {call.kwargs["Key"]: call.kwargs["Body"] for call in client.put_object.call_args_list}
        cover_key = routes.list_gallery_items()[0].image_url.removeprefix("https://example.com/")
        detail_key = routes.get_gallery_item(item.id).images[0].image_url.removeprefix("https://example.com/")
        client.put_object.assert_called_once()
        self.assertEqual(client.put_object.call_args.kwargs["ContentType"], "image/avif")
        self.assertRegex(cover_key, r"^gallery/[0-9a-f]{32}-sky\.avif$")
        self.assertEqual(cover_key, detail_key)
        self.assertTrue(routes.get_gallery_cover(item.id).image_url.endswith(cover_key))
        self.assertEqual(Image.open(BytesIO(objects[cover_key])).size, (1600, 800))

    def test_failed_gallery_replacement_keeps_previous_images(self):
        old = self.gallery()
        client = routes.get_s3_client()
        client.put_object.side_effect = [None, routes.BotoCoreError()]
        uploads = [self.upload("one.png"), self.upload("two.png")]
        with self.assertRaises(HTTPException) as failed:
            routes.update_gallery_item(old.id, "Changed", "Test", "55", None, None, uploads, self.auth)
        self.assertEqual(failed.exception.status_code, 503)
        uploaded = client.put_object.call_args_list[-2].kwargs["Key"]
        client.delete_object.assert_called_once_with(Bucket="test", Key=uploaded)
        self.assertEqual(routes.get_gallery_item(old.id), old)

    def test_upload_failure_does_not_save_partial_order_or_send_email(self):
        client = routes.get_s3_client()
        client.put_object.side_effect = [None, routes.BotoCoreError()]
        with self.assertRaises(HTTPException) as failed:
            routes.create_commission_request(self.tasks, "Customer", "c@example.com", "12345", None, "Custom", "Test", "Oil", "Large", [self.upload("same.png"), self.upload("same.png")])
        self.assertEqual(failed.exception.status_code, 503)
        self.assertFalse(self.tasks.tasks)
        keys = [call.kwargs["Key"] for call in client.put_object.call_args_list]
        self.assertNotEqual(keys[0], keys[1])
        client.delete_object.assert_called_once_with(Bucket="test", Key=keys[0])
        with self.sessions() as session:
            self.assertEqual(session.scalar(text("select count(*) from commission_requests")), 0)

    def test_background_email_failures_do_not_block_other_recipients(self):
        receipt = routes.create_commission_request(self.tasks, "Customer", "c@example.com", "12345", None, "Custom", "Test", "Oil", "Large", [])
        self.assertEqual(routes.get_order(receipt.order_number, None).status, "Submitted")
        routes.send_plain_email.assert_not_called()
        routes.send_plain_email.side_effect = [TimeoutError, True]
        with self.assertLogs(routes.logger, "WARNING") as logs:
            self.deliver()
        self.assertEqual(routes.send_plain_email.call_count, 2)
        self.assertEqual(logs.records[0].order_number, receipt.order_number)
        self.assertEqual(logs.records[0].error_type, "TimeoutError")
        self.assertNotIn("c@example.com", logs.output[0])

    def test_order_images_append_original_files_for_each_order_kind(self):
        png = BytesIO()
        Image.new("RGB", (2, 2), "blue").save(png, format="PNG")
        content = png.getvalue()
        commission_number, gallery_number, inquiry_number = ("KC-000123457", "KC-000123458", "KC-000123459")
        with self.sessions() as session:
            commission = CommissionRequest(order_number=commission_number, customer_name="Buyer", customer_email="buyer@example.com", customer_phone="", instructions="", medium="", size="", status_id=routes.get_status_by_name(session, routes.STATUS_SUBMITTED).id)
            gallery = GalleryOrder(order_number=gallery_number, item_title="Artwork", item_image_url="https://example.com/gallery.png", amount_cents=2500, customer_name="Buyer", customer_email="buyer@example.com", stripe_checkout_session_id="cs_order_images", is_paid=True)
            inquiry = GalleryInquiry(order_number=inquiry_number, item_title="Artwork inquiry", item_image_url="https://example.com/inquiry.png", customer_email="buyer@example.com", status_id=routes.get_status_by_name(session, routes.STATUS_INQUIRY).id)
            session.add_all([commission, gallery, inquiry])
            session.flush()
            session.add(CommissionFile(commission_request_id=commission.id, file_name="reference.png", s3_key="commissions/existing", content_type="image/png", size_bytes=100))
            session.commit()

        client = routes.get_s3_client()
        for number, existing_name, authorization in (
            (commission_number, "reference.png", None),
            (gallery_number, "Artwork", self.auth),
            (inquiry_number, "Artwork inquiry", None),
        ):
            with self.subTest(order=number):
                with patch.object(routes, 'prepare_image_upload') as convert:
                    upload = UploadFile(BytesIO(content), filename="added.png", headers=Headers({"content-type": "image/png"}))
                    response = routes.add_order_image(number[-6:], upload)
                    convert.assert_not_called()
                self.assertLess(response.id, 0)
                self.assertEqual(response.content_type, "image/png")
                self.assertEqual(response.size_bytes, len(content))
                self.assertEqual(response.file_name, "added.png")
                self.assertEqual(client.put_object.call_args.kwargs["Body"], content)
                self.assertEqual(client.put_object.call_args.kwargs["ContentType"], "image/png")
                order = routes.get_order(number, authorization)
                self.assertEqual([file.file_name for file in order.files], [existing_name, "added.png"])
                self.assertEqual(order.files[-1], response)
                self.assertEqual(routes.get_order_image(number, response.id), response)
                self.assertEqual(routes.get_order_image(number, order.files[0].id), order.files[0])
                other = gallery_number if number == commission_number else commission_number
                with self.assertRaises(HTTPException) as wrong_order:
                    routes.get_order_image(other, response.id)
                self.assertEqual(wrong_order.exception.status_code, 404)

        with self.assertRaises(HTTPException) as invalid:
            routes.add_order_image(commission_number, self.upload("invalid.png"))
        self.assertEqual(invalid.exception.status_code, 400)
        self.assertEqual(client.put_object.call_count, 3)
        with self.sessions() as session:
            self.assertEqual(session.scalar(text("select count(*) from order_images")), 3)

    def test_gallery_inquiry_paid_order_and_reward_lookup(self):
        item = self.gallery()
        inquiry = routes.create_gallery_inquiry(item.id, GalleryInquiryRequest(customer_email='buyer@example.com', body='First Question'), self.tasks)
        number = inquiry.order_number
        original_comments = routes.list_order_comments(number)
        self.deliver()
        quote = routes.set_order_quote(number, QuoteRequest(quote_amount='27.50'), self.tasks, self.auth)
        attachment = BytesIO()
        Image.new("RGB", (2, 2), "blue").save(attachment, format="PNG")
        attachment.seek(0)
        image = routes.add_order_image(number, UploadFile(attachment, filename="reference.png"))
        with self.sessions() as session:
            original_id = session.scalar(text("select id from gallery_inquiries where order_number = :number"), {"number": number})

        checkout = routes.stripe.checkout.Session.construct_from({"id": "cs_test", "url": "https://checkout.stripe.com/cs_test"}, None)
        with patch.object(routes.stripe.checkout.Session, "create", return_value=checkout) as create:
            self.assertEqual(routes.create_gallery_inquiry_checkout(number, self.tasks), {"url": checkout.url})
        payload = create.call_args.kwargs
        self.assertEqual(payload["metadata"]["order_number"], number)
        self.assertEqual(payload["metadata"]["order_kind"], "gallery_inquiry")
        self.assertEqual(payload["shipping_address_collection"]["allowed_countries"], ["US", "CA", "GB", "AU", "NZ"])
        self.assertTrue(payload["success_url"].endswith(f"/order/{number}?checkout_session_id={{CHECKOUT_SESSION_ID}}"))
        self.assertTrue(payload["cancel_url"].endswith(f"/order/{number}"))
        self.assertEqual(routes.get_order(number, None).status, "Inquiry")

        checkout.metadata = payload["metadata"]
        checkout.status = "complete"
        checkout.payment_status = "paid"
        checkout.customer_details = {"email": "buyer@example.com", "name": "Mixed Buyer"}
        checkout.shipping_details = {"name": "Mixed Buyer", "address": {"city": "New York"}}
        event = {"type": "checkout.session.completed", "data": {"object": checkout}}
        with (
            patch.object(routes, "ADMIN_EMAIL", "admin@example.com"),
            patch.object(routes, "STRIPE_WEBHOOK_SECRET", "whsec_test"),
            patch.object(routes.stripe.Webhook, "construct_event", return_value=event),
            patch.object(routes.stripe.checkout.Session, "retrieve", return_value=checkout),
        ):
            routes.send_plain_email.reset_mock()
            asyncio.run(routes.stripe_webhook(Mock(body=AsyncMock(return_value=b"{}")), self.tasks, "test-signature"))
            paid = routes.confirm_checkout(number, CheckoutConfirmRequest(checkout_session_id=checkout.id), self.tasks)
            routes.send_plain_email.assert_not_called()
            self.deliver()
            self.assertEqual([call.args[0] for call in routes.send_plain_email.call_args_list], ["admin@example.com", "buyer@example.com"])

        self.assertEqual((paid.order_number, paid.order_kind, paid.status), (number, "gallery", "Ordered"))
        self.assertEqual(routes.list_order_comments(number), original_comments)
        self.assertFalse(paid.purchased_by_another_buyer)
        self.assertEqual(paid.quote_items, quote.quote_items)
        self.assertEqual(paid.files[-1], image)
        self.assertIsNone(paid.shipping_city)
        with self.sessions() as session:
            self.assertEqual(session.scalar(text("select count(*) from gallery_orders")), 0)
            self.assertEqual(session.scalar(text("select id from gallery_inquiries")), original_id)
            self.assertEqual(session.scalar(text("select stripe_checkout_session_id from gallery_inquiries")), checkout.id)
        self.assertTrue(routes.get_gallery_item(item.id).is_sold)
        background_tasks = BackgroundTasks()
        comment = routes.create_comment(number, CommissionCommentRequest(body="Ready to ship"), background_tasks, self.auth)
        self.assertEqual(len(background_tasks.tasks), 1)
        notification = background_tasks.tasks[0]
        notification.func(*notification.args, **notification.kwargs)
        comments = routes.list_order_comments(number)
        self.assertEqual(comments[0], original_comments[0])
        self.assertEqual(comments[-1].id, comment.id)
        self.assertIsNotNone(comments[-1].email_sent_at)
        routes.update_order_status(number, StatusUpdateRequest(status="Shipped", tracking_link="https://example.com/track"), self.tasks, self.auth)
        delivered = routes.update_order_status(number, StatusUpdateRequest(status="Delivered"), self.tasks, self.auth)
        self.assertEqual(delivered.status, "Delivered")
        self.assertEqual(routes.get_order(number, self.auth).shipping_city, "New York")
        review = routes.submit_order_review(number, ReviewRequest(rating=4, body="Lovely CASE"), self.tasks)
        self.assertEqual(review.rating, 4)
        summaries = routes.list_admin_orders(1, 1, self.auth)
        self.assertEqual(summaries.total, 1)
        self.assertEqual((summaries.items[0].order_number, summaries.items[0].order_kind), (number, "gallery"))


if __name__ == '__main__':
    unittest.main()
