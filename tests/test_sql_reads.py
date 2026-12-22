import asyncio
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
from app.models import Base, CommissionCategory, CommissionFile, CommissionRequest, GalleryInquiry, GalleryOrder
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
                        routes.confirm_checkout(number, confirmation)
                    self.assertEqual(unpaid.exception.status_code, 400)
                    asyncio.run(routes.stripe_webhook(request, 'test-signature'))
                    self.assertIsNone(routes.get_order(number, self.auth).shipping_line1)

                    checkout.payment_status = 'paid'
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

        with (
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

        with self.assertRaises(HTTPException) as invalid:
            routes.add_order_image(commission_number, self.upload("invalid.png"))
        self.assertEqual(invalid.exception.status_code, 400)
        self.assertEqual(client.put_object.call_count, 3)
        with self.sessions() as session:
            self.assertEqual(session.scalar(text("select count(*) from order_images")), 3)

    def test_gallery_inquiry_paid_order_and_reward_lookup(self):
        item = self.gallery()
        inquiry = routes.create_gallery_inquiry(item.id, GalleryInquiryRequest(customer_email='buyer@example.com', body='First Question'))
        number = inquiry.order_number
        quote = routes.set_order_quote(number, QuoteRequest(quote_amount='27.50'), self.auth)
        attachment = BytesIO()
        Image.new("RGB", (2, 2), "blue").save(attachment, format="PNG")
        attachment.seek(0)
        image = routes.add_order_image(number, UploadFile(attachment, filename="reference.png"))
        with self.sessions() as session:
            original_id = session.scalar(text("select id from gallery_inquiries where order_number = :number"), {"number": number})

        checkout = routes.stripe.checkout.Session.construct_from({"id": "cs_test", "url": "https://checkout.stripe.com/cs_test"}, None)
        with patch.object(routes.stripe.checkout.Session, "create", return_value=checkout) as create:
            self.assertEqual(routes.create_gallery_inquiry_checkout(number), {"url": checkout.url})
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
            asyncio.run(routes.stripe_webhook(Mock(body=AsyncMock(return_value=b"{}")), "test-signature"))
            paid = routes.confirm_checkout(number, CheckoutConfirmRequest(checkout_session_id=checkout.id))
            self.assertEqual([call.args[0] for call in routes.send_plain_email.call_args_list], ["admin@example.com", "buyer@example.com"])

        self.assertEqual((paid.order_number, paid.order_kind, paid.status), (number, "gallery", "Ordered"))
        self.assertEqual(paid.comments, inquiry.comments)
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
        self.assertEqual(comments[0], inquiry.comments[0])
        self.assertEqual(comments[-1].id, comment.id)
        self.assertIsNotNone(comments[-1].email_sent_at)
        routes.update_order_status(number, StatusUpdateRequest(status="Shipped", tracking_link="https://example.com/track"), self.auth)
        delivered = routes.update_order_status(number, StatusUpdateRequest(status="Delivered"), self.auth)
        self.assertEqual(delivered.shipping_city, "New York")
        review = routes.submit_order_review(number, ReviewRequest(rating=4, body="Lovely CASE"))
        self.assertEqual(review.review.rating, 4)
        summaries = routes.list_admin_orders(1, 1, self.auth)
        self.assertEqual(summaries.total, 1)
        self.assertEqual((summaries.items[0].order_number, summaries.items[0].order_kind), (number, "gallery"))


if __name__ == '__main__':
    unittest.main()
