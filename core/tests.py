import json
from datetime import datetime, timezone as dt_timezone
from unittest.mock import patch
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from authentication.models import User
from core.models import OrderActivityLog
from core.services.hostinger_utils import SchemaSafeRow
from core.services.order_detail_service import (
    build_enriched_order_items,
    build_pipeline_steps,
    build_unified_order_logs,
    to_ist_datetime,
)
from core.services.product_detail_service import (
    build_shade_groups_matrix,
    compute_display_price,
    compute_ex_gst_base,
    is_product_active,
    resolve_effective_commission_rate,
)


class ProductDetailServiceTests(TestCase):
    def test_gst_inclusive_price_and_display_price_formulas(self):
        # Entered Rs 1180 with 18% GST included -> Ex-GST Base = Rs 1000.00 -> +33.33% = Rs 1333.30
        self.assertEqual(compute_ex_gst_base(1180, is_gst_included=True, gst_rate=18), 1000.00)
        self.assertEqual(compute_display_price(1180, 33.33, is_gst_included=True, gst_rate=18), 1333.30)

        # Exclusive of GST -> Base stays Rs 1000.00 -> +25% = Rs 1250.00
        self.assertEqual(compute_ex_gst_base(1000, is_gst_included=False, gst_rate=18), 1000.00)
        self.assertEqual(compute_display_price(1000, 25.0, is_gst_included=False, gst_rate=18), 1250.00)

    def test_commission_precedence_hierarchy(self):
        sub = SchemaSafeRow({'id': 3, 'name': 'Emulsion Sub', 'commission_rate': 15.0})
        cat = SchemaSafeRow({'id': 2, 'name': 'Emulsion', 'commission_rate': 20.0})
        main = SchemaSafeRow({'id': 1, 'name': 'Paint', 'commission_rate': 25.0})
        comp = SchemaSafeRow({'id': 9, 'name': 'Sky Paints', 'comission': 18.0})

        rate, src = resolve_effective_commission_rate(sub, cat, main, comp)
        self.assertEqual(rate, 15.0)
        self.assertIn('Sub-Category', src)

        rate, src = resolve_effective_commission_rate(None, cat, main, comp)
        self.assertEqual(rate, 20.0)
        self.assertIn('Category', src)

        rate, src = resolve_effective_commission_rate(None, None, main, comp)
        self.assertEqual(rate, 25.0)
        self.assertIn('Main Category', src)

        rate, src = resolve_effective_commission_rate(None, None, None, comp)
        self.assertEqual(rate, 18.0)
        self.assertIn('Company Agreement', src)

        rate, src = resolve_effective_commission_rate(None, None, None, None)
        self.assertEqual(rate, 33.33)
        self.assertIn('33.33%', src)

    def test_is_product_active_handles_enum_and_int(self):
        self.assertTrue(is_product_active('Active'))
        self.assertTrue(is_product_active('1'))
        self.assertTrue(is_product_active(1))
        self.assertFalse(is_product_active('Deactive'))
        self.assertFalse(is_product_active(0))
        self.assertFalse(is_product_active(None))

    def test_build_shade_groups_matrix_reconciles_json_and_extra_attributes(self):
        shade_groups_json = json.dumps([
            {
                'group_id': 'group_1',
                'name': 'Light Shades',
                'shades': [10],
                'is_gst_included': 1,
                'gst_rate': 18,
                'packs': {},
            }
        ])
        product = SchemaSafeRow({
            'id': 263,
            'tax': 18.0,
            'shade_groups': shade_groups_json,
        })
        raw_attrs = [
            SchemaSafeRow({
                'id': 1,
                'color': '10',
                'quantity': '5',
                'group_name': 'Light Shades',
                'seller_price': 1180.0,
                'price': 1333.30,
                'mrp': 1600.0,
                'is_gst_included': 1,
                'gst_rate': 18.0,
                'pack_litres': 4.0,
            }),
            SchemaSafeRow({
                'id': 2,
                'color': '11',
                'quantity': '5',
                'group_name': 'Deep Shades',
                'seller_price': 1200.0,
                'price': 1600.0,
                'oldprice': 1800.0,
                'is_gst_included': 0,
                'gst_rate': 18.0,
                'pack_litres': 4.0,
            }),
        ]
        shade_map = {
            10: SchemaSafeRow({'id': 10, 'name': 'Ivory White', 'hexcode': '#FFFDF5'}),
            11: SchemaSafeRow({'id': 11, 'name': 'Signal Red', 'hexcode': '#C8102E'}),
        }
        pack_map = {
            5: SchemaSafeRow({'id': 5, 'name': '4 Ltr', 'pcs': 4}),
        }

        groups, skus = build_shade_groups_matrix(product, raw_attrs, shade_map, pack_map, commission_rate=33.33)
        self.assertEqual(len(groups), 2)
        self.assertEqual(groups[0]['name'], 'Light Shades')
        self.assertTrue(groups[0]['is_gst_included'])
        self.assertEqual(groups[0]['packs'][0]['pack_name'], '4 Ltr')
        self.assertEqual(groups[0]['packs'][0]['pack_pcs'], 4)
        self.assertEqual(groups[0]['packs'][0]['ex_gst_base'], 1000.0)
        self.assertEqual(groups[1]['name'], 'Deep Shades')
        self.assertEqual(groups[1]['shades_info'][0]['hexcode'], '#C8102E')
        self.assertEqual(len(skus), 2)


class ProductDetailViewTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_user(
            username='crmadmin',
            email='admin@apnifactory.local',
            password='Password123!',
            role='admin',
            is_superuser=True,
            is_staff=True,
        )
        self.employee_user = User.objects.create_user(
            username='crmemp',
            email='emp@apnifactory.local',
            password='Password123!',
            role='employee',
        )
        self.sample_payload = {
            'product': SchemaSafeRow({
                'id': 263,
                'user_id': 57,
                'name': 'SPARK SHINE SOLVENT EMULSION',
                'title': 'High gloss emulsion',
                'slug': 'spark-shine-solvent-emulsion-712207',
                'hsncode': '32091010',
                'tax': 18.0,
                'approval_status': 'pending_review',
                'description': 'Premium washable solvent emulsion.',
            }),
            'is_active': True,
            'approval_label': 'Pending Review',
            'approval_color': 'warning',
            'has_gst_included': True,
            'show_on_home': False,
            'main_category': SchemaSafeRow({'id': 1, 'name': 'Paint & Distemper'}),
            'category': SchemaSafeRow({'id': 2, 'name': 'Metallic Paints'}),
            'sub_category': None,
            'brand': SchemaSafeRow({'id': 3, 'name': 'SPARK SHINE', 'trademarkno': ''}),
            'brand_tm_label': 'Unregistered',
            'brand_tm_color': 'secondary',
            'seller_user': SchemaSafeRow({'id': 57, 'name': 'ALKA GOYAL'}),
            'company': SchemaSafeRow({'id': 8, 'name': 'Spark Coatings', 'gst': '09AAACS1234A1Z5', 'allow_purchase': True}),
            'media': {
                'primary_url': 'https://example.com/p.jpg',
                'home_url': None,
                'has_processed_image': False,
                'processed_image_url': None,
                'gallery_urls': [],
            },
            'commission_rate': 33.33,
            'commission_source': 'Platform Default (33.33%)',
            'shade_groups': [
                {
                    'group_id': 'group_1',
                    'number': 1,
                    'name': 'Standard Shades',
                    'shades': [10],
                    'shades_info': [{'id': 10, 'name': 'Pearl Gold', 'hexcode': '#D4AF37'}],
                    'is_gst_included': True,
                    'gst_rate': 18.0,
                    'packs': [
                        {
                            'pack_id': 5,
                            'pack_name': '1 Ltr',
                            'pack_pcs': 12,
                            'seller_price': 118.0,
                            'ex_gst_base': 100.0,
                            'price': 133.33,
                            'calc_display_price': 133.33,
                            'mrp': 160.0,
                            'pack_litres': 1.0,
                            'is_gst_included': True,
                            'gst_rate': 18.0,
                        }
                    ],
                }
            ],
            'sku_rows': [],
            'price_summary': {
                'sku_count': 1,
                'group_count': 1,
                'shade_count': 1,
                'pack_count': 1,
                'min_display_price': 133.33,
                'max_display_price': 133.33,
                'min_factory_price': 118.0,
                'max_factory_price': 118.0,
            },
            'review_histories': [],
            'customer_reviews': [],
            'recent_paid_orders': [],
            'paid_order_count': 0,
            'total_units_sold': 0,
            'total_paid_revenue': 0.0,
        }

    def test_product_detail_requires_login(self):
        resp = self.client.get(reverse('product_detail', args=[263]))
        self.assertEqual(resp.status_code, 302)

    @patch('core.services.product_detail_service.get_product_detail_payload')
    def test_admin_sees_shade_group_matrix_commission_and_review_controls(self, mock_payload):
        mock_payload.return_value = self.sample_payload
        self.client.force_login(self.admin_user)
        resp = self.client.get(reverse('product_detail', args=[263]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'SPARK SHINE SOLVENT EMULSION')
        self.assertContains(resp, 'Shade Groups &amp; Pricing Matrix')
        self.assertContains(resp, 'Pearl Gold')
        self.assertContains(resp, '(12 pcs/ box)')
        self.assertContains(resp, 'Ex-GST Base: ₹100.00')
        self.assertContains(resp, '+33.33%')
        self.assertContains(resp, 'Admin Catalogue Review')

    @patch('core.services.product_detail_service.get_product_detail_payload')
    def test_employee_cannot_see_commission_or_admin_controls_and_post_is_blocked(self, mock_payload):
        mock_payload.return_value = self.sample_payload
        self.client.force_login(self.employee_user)
        resp = self.client.get(reverse('product_detail', args=[263]))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'SPARK SHINE SOLVENT EMULSION')
        self.assertNotContains(resp, '+33.33% commission')
        self.assertNotContains(resp, 'Admin Catalogue Review')

        post_resp = self.client.post(reverse('product_detail', args=[263]), {'action': 'toggle_status'}, follow=True)
        self.assertContains(post_resp, 'Only Admins can update product status')


class OrderDetailAndLogsTests(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_user(
            username='ordadmin',
            email='ordadmin@apnifactory.local',
            password='Password123!',
            role='admin',
            is_superuser=True,
            is_staff=True,
        )

    def test_to_ist_datetime_converts_utc_without_double_shift(self):
        naive_utc = datetime(2026, 12, 21, 9, 21, 0)
        ist_dt = to_ist_datetime(naive_utc)
        self.assertEqual(ist_dt.strftime('%Y-%m-%d %H:%M'), '2026-12-21 14:51')

        aware_utc = datetime(2026, 12, 21, 9, 21, 0, tzinfo=dt_timezone.utc)
        ist_dt2 = to_ist_datetime(aware_utc)
        self.assertEqual(ist_dt2.strftime('%Y-%m-%d %H:%M'), '2026-12-21 14:51')

        # Already IST aware stays IST
        ist_dt3 = to_ist_datetime(ist_dt2)
        self.assertEqual(ist_dt3.strftime('%Y-%m-%d %H:%M'), '2026-12-21 14:51')

    def test_build_enriched_order_items_sums_all_variant_subtotals(self):
        attrs = json.dumps([
            {'color': 'Blue', 'boxpacking': '1 Ltr', 'boxpcs': 12, 'qty': 1, 'unitprice': 0.20, 'totalprice': 0.20},
            {'color': 'Blue', 'boxpacking': '500 ML', 'boxpcs': 24, 'qty': 2, 'unitprice': 0.40, 'totalprice': 0.80},
            {'color': 'Red', 'boxpacking': '5 LTR', 'boxpcs': 4, 'qty': 1, 'unitprice': 1.50, 'totalprice': 1.50},
        ])
        od_rows = [SchemaSafeRow({'id': 1, 'product_id': 45, 'productname': 'Hand Wash Liquid', 'hsn': '34013000', 'attribute': attrs})]
        products = {45: SchemaSafeRow({'id': 45, 'name': 'Hand Wash Liquid', 'user_id': 38, 'brand_id': 2, 'category_id': 3})}
        brands = {2: SchemaSafeRow({'id': 2, 'name': 'Mr Shine'})}
        cats = {3: SchemaSafeRow({'id': 3, 'name': 'Home Care'})}
        users = {38: SchemaSafeRow({'id': 38, 'name': 'ZUZER MALAK'})}
        companies = {38: SchemaSafeRow({'user_id': 38, 'name': 'SKY PRODUCTS', 'mobile': '9806476715', 'city': 'RAIPUR'})}

        items, totals = build_enriched_order_items(
            od_rows, products, brands, cats, users, companies, shades_by_name={'blue': '#1D4ED8'}
        )
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['item_total_qty'], 4)
        self.assertEqual(items[0]['item_total_amount'], 2.50)
        self.assertEqual(items[0]['variants'][0]['shade_hex'], '#1D4ED8')
        self.assertEqual(totals['total_qty'], 4)
        self.assertEqual(totals['items_subtotal'], 2.50)

    def test_pipeline_steps_and_delivered_fallback_message(self):
        steps, msg = build_pipeline_steps('delivered', is_paid=True, payment_bucket='paid')
        self.assertTrue(all(s['done'] for s in steps))
        self.assertIn('delivered', msg.lower())

    def test_unified_logs_and_order_detail_view_and_exports(self):
        dt_created = to_ist_datetime(datetime(2026, 12, 21, 9, 21, 0))
        mock_payload = {
            'order': SchemaSafeRow({
                'id': 58,
                'orderno': 'AF20261221135314',
                'customer_id': 6,
                'user_id': 38,
                'grandtotal': 7.93,
                'netamount': 6.72,
                'taxamount': 1.21,
                'sellercouponamount': 0.0,
                'admincouponamount': 0.0,
                'payment_status': 'paid',
            }),
            'order_created_ist': dt_created,
            'order_paid_ist': dt_created,
            'order_items': [
                {
                    'id': 1,
                    'product_id': 45,
                    'product_exists': True,
                    'productname': 'Hand Wash Liquid',
                    'product_image': 'https://example.com/p.png',
                    'original_image': 'https://example.com/p.png',
                    'hsn': '34013000',
                    'brand_name': 'Mr Shine',
                    'category_name': 'Cleaners',
                    'vendor_info': {'user_id': 38, 'name': 'ZUZER MALAK', 'company': 'SKY PRODUCTS', 'mobile': '9806476715', 'city': 'RAIPUR'},
                    'variants': [
                        {'color': 'Blue', 'shade_hex': '#1D4ED8', 'boxpacking': '1 Ltr', 'box_pcs': 12, 'qty': 1, 'pr_price': 2.50, 'unit_price': 2.50, 'coupon': 0.0, 'after_coupon': 2.50, 'tax_pct': 18.0, 'tax_amount': 0.45, 'total_price': 2.50}
                    ],
                    'item_total_qty': 1,
                    'item_total_amount': 2.50,
                    'item_tax_total': 0.45,
                    'item_discount_total': 0.0,
                }
            ],
            'items_totals': {'items_count': 1, 'total_qty': 1, 'items_subtotal': 2.50, 'items_tax_total': 0.45, 'items_discount_total': 0.0},
            'items_count': 1,
            'total_qty': 1,
            'order_tracks': [SchemaSafeRow({'id': 9, 'transname': 'Prem Transport', 'lrno': '1324', 'invoiceno': 'AFC-0987-099', 'ewaybillno': 'EWB123456', 'created_at': datetime(2026, 12, 21, 10, 0), 'created_at_ist': to_ist_datetime(datetime(2026, 12, 21, 10, 0)), 'text': 'Dispatched'})],
            'order_statuses': [SchemaSafeRow({'id': 10, 'status': 'Delivered', 'msg': 'Buyer confirmed delivery', 'created_at': datetime(2026, 12, 21, 11, 0), 'created_at_ist': to_ist_datetime(datetime(2026, 12, 21, 11, 0))})],
            'latest_status': SchemaSafeRow({'id': 10, 'status': 'Delivered', 'msg': 'Buyer confirmed delivery'}),
            'latest_track': SchemaSafeRow({'id': 9, 'transname': 'Prem Transport', 'lrno': '1324', 'invoiceno': 'AFC-0987-099', 'ewaybillno': 'EWB123456'}),
            'latest_txn': SchemaSafeRow({'id': 1, 'status': 'success', 'txnmethod': 'payu', 'txnid': 'TXN58'}),
            'order_txns': [SchemaSafeRow({'id': 1, 'status': 'success', 'txnmethod': 'payu', 'txnid': 'TXN58', 'amount': 7.93, 'created_at_ist': dt_created})],
            'order_fulfilment': None,
            'order_settlement': SchemaSafeRow({
                'settlement_ref': 'SET-0058', 'settlement_status': 'eligible',
                'gross_order_amount': 7.93, 'commission_amount': 1.50, 'commission_gst_amount': 0.27,
                'tcs_amount': 0.03, 'approved_return_deduction': 0.0, 'disputed_hold_amount': 0.0,
                'net_seller_payable': 6.13, 'commission_invoice_no': 'AF/COM/2026/00058',
            }),
            'payout_countdown': {'days_elapsed': 21, 'days_remaining': 0, 'progress_percent': 100},
            'wallet_rows': [],
            'invoice_rows': [],
            'return_requests': [],
            'buyer_customer': SchemaSafeRow({'id': 6, 'name': 'sagar gurjar', 'mobile': '9340547135', 'email': 'sagar@test.com', 'gstorpan': '23ABCDE1234F1Z5'}),
            'buyer_fallback_name': 'sagar gurjar',
            'dispatch_summary': {'transporter': 'Prem Transport', 'transporter_contact': '9632587410', 'lr_no': '1324', 'billty_url': '', 'seller_invoice_no': 'AFC-0987-099', 'seller_invoice_url': '', 'ewaybill_no': 'EWB123456', 'ewaybill_url': ''},
            'h_user': SchemaSafeRow({'id': 38, 'name': 'ZUZER MALAK', 'email': 'zuzer@test.com'}),
            'h_company': SchemaSafeRow({'id': 1, 'name': 'SKY PRODUCTS', 'mobile': '9806476715', 'city': 'RAIPUR', 'state': 'CHHATTISGARH'}),
            'seller_bank': None,
            'address_data': {'name': 'sagar gurjar', 'landmark1': 'K62, Kalndi Gold City', 'city': 'INDORE', 'state': 'MADHYA PRADESH', 'pincode': '452010'},
            'tax_details': [],
            'admin_coupon_detail': None,
            'is_paid': True,
            'payment_bucket': 'paid',
            'pipeline_bucket': 'delivered',
            'display_status': 'Delivered',
            'pipeline_steps': build_pipeline_steps('delivered', True, 'paid')[0],
            'latest_update_msg': 'Buyer confirmed delivery',
            'crm_logs': [],
            'unified_logs': build_unified_order_logs(
                SchemaSafeRow({'id': 58, 'orderno': 'AF20261221135314', 'customer_id': 6, 'grandtotal': 7.93, 'netamount': 6.72, 'taxamount': 1.21, 'created_at': datetime(2026, 12, 21, 9, 21, 0)}),
                [], [], [], None, None, [], [], [], []
            ),
        }

        self.client.force_login(self.admin_user)
        with patch('core.services.order_detail_service.get_order_detail_payload', return_value=mock_payload):
            resp = self.client.get(reverse('order_detail', args=[58]))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'AF20261221135314')
            self.assertContains(resp, '02:51 PM IST')
            self.assertContains(resp, 'EWB123456')
            self.assertContains(resp, 'AF/COM/2026/00058')
            self.assertContains(resp, 'Complete Order Activity &amp; Audit Logs')
            self.assertTrue(OrderActivityLog.objects.filter(hostinger_order_id=58, event_type='viewed').exists())

            post_resp = self.client.post(reverse('order_detail', args=[58]), {
                'action': 'add_order_log',
                'event_type': 'call_followup',
                'title': 'Confirmed with transporter',
                'details': 'LR 1324 verified with Prem Transport',
            })
            self.assertEqual(post_resp.status_code, 302)
            self.assertTrue(OrderActivityLog.objects.filter(hostinger_order_id=58, event_type='call_followup').exists())

            csv_resp = self.client.get(reverse('export_single_order_logs', args=[58]) + '?format=csv')
            self.assertEqual(csv_resp.status_code, 200)
            self.assertIn('text/csv', csv_resp['Content-Type'])
            self.assertIn('AF20261221135314', csv_resp.content.decode('utf-8'))

            all_csv = self.client.get(reverse('export_all_order_logs_csv'))
            self.assertEqual(all_csv.status_code, 200)
            self.assertIn('Confirmed with transporter', all_csv.content.decode('utf-8'))


class BuyerGstSyncTests(TestCase):
    def test_is_valid_gstin_and_crm_verify_sync(self):
        from core.models import Customer, VerifiedGST
        from core.services.buyer_gst_service import is_valid_gstin, verify_and_sync_buyer_gst

        self.assertTrue(is_valid_gstin('08aaaca3622k1zv'))
        self.assertFalse(is_valid_gstin('ABCDE1234F'))
        self.assertFalse(is_valid_gstin(''))

        local_c = Customer.objects.create(
            first_name='Apex',
            last_name='Buyer',
            phone='919876543210',
        )

        def fake_verifier(gst):
            return (
                True,
                {
                    'gstin': gst,
                    'legal_name': 'APEX TRADERS PVT LTD',
                    'business_name': 'APEX PAINTS',
                    'status': 'Active',
                    'taxpayer_type': 'Regular',
                    'registration_date': '2020-01-01',
                    'address': {'full': 'Jaipur, Rajasthan'},
                },
                None,
            )

        with patch('core.services.buyer_gst_service.connections') as mock_conns:
            mock_cur = mock_conns.__getitem__.return_value.cursor.return_value.__enter__.return_value
            mock_cur.fetchall.return_value = [('gstorpan',), ('gst_verified',), ('gst_legal_name',), ('gst_address',)]
            mock_cur.fetchone.return_value = ('9876543210', '9876543210')

            ok, msg, _ = verify_and_sync_buyer_gst(77, '08aaaca3622k1zv', verifier_fn=fake_verifier)
            self.assertTrue(ok, msg)
            self.assertTrue(VerifiedGST.objects.filter(gst_number='08AAACA3622K1ZV').exists())
            local_c.refresh_from_db()
            self.assertTrue(local_c.is_gst_verified)
            self.assertEqual(local_c.gst_number, '08AAACA3622K1ZV')
            self.assertEqual(local_c.company_name, 'APEX PAINTS')


class CompanyProfileStaffAndAssignmentTests(TransactionTestCase):
    databases = {'default', 'hostinger_db'}

    def _create_hostinger_tables(self):
        from django.db import connections
        conn = connections['hostinger_db']
        ddl = """
                DROP TABLE IF EXISTS company_audit_logs;
                DROP TABLE IF EXISTS seller_staff;
                DROP TABLE IF EXISTS seller_roles;
                DROP TABLE IF EXISTS main_categories;
                DROP TABLE IF EXISTS brands;
                DROP TABLE IF EXISTS bank_details;
                DROP TABLE IF EXISTS products;
                DROP TABLE IF EXISTS orderdetail;
                DROP TABLE IF EXISTS orders;
                DROP TABLE IF EXISTS wallet;
                DROP TABLE IF EXISTS credits;
                DROP TABLE IF EXISTS faqs;
                DROP TABLE IF EXISTS pages;
                DROP TABLE IF EXISTS tickets;
                DROP TABLE IF EXISTS shade_cards;
                DROP TABLE IF EXISTS advertisements;
                DROP TABLE IF EXISTS Admin;
                DROP TABLE IF EXISTS companies;
                DROP TABLE IF EXISTS users;

                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    name TEXT,
                    email TEXT,
                    email_verified_at TEXT,
                    password TEXT,
                    remember_token TEXT,
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE Admin (
                    id INTEGER PRIMARY KEY,
                    attribute TEXT,
                    value TEXT,
                    usedin TEXT,
                    created_at TEXT,
                    updated_at TEXT
                );
                CREATE TABLE main_categories (
                    id INTEGER PRIMARY KEY,
                    name TEXT,
                    title TEXT,
                    image TEXT,
                    status INTEGER,
                    created_at TEXT,
                    updated_at TEXT,
                    sequence INTEGER
                );
                CREATE TABLE companies (
                    id INTEGER PRIMARY KEY,
                    name TEXT,
                    status TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    user_id INTEGER,
                    email TEXT,
                    mobile TEXT,
                    maincategory_id INTEGER,
                    gst TEXT,
                    gst_legal_name TEXT,
                    gst_trade_name TEXT,
                    gst_status TEXT,
                    gst_taxpayer_type TEXT,
                    gst_registration_date TEXT,
                    gst_constitution TEXT,
                    gst_nature_of_business TEXT,
                    gst_state_jurisdiction TEXT,
                    gst_central_jurisdiction TEXT,
                    gst_einvoice_status TEXT,
                    gst_cancellation_date TEXT,
                    gst_last_updated_date TEXT,
                    gst_verified_at TEXT,
                    gst_provider TEXT,
                    gst_address_details TEXT,
                    gst_raw_payload TEXT,
                    crn TEXT,
                    minordervalue REAL,
                    photo TEXT,
                    logo TEXT,
                    city TEXT,
                    state TEXT,
                    pincode TEXT,
                    address TEXT,
                    comission REAL,
                    allow_purchase INTEGER,
                    restricted_city TEXT
                );
                CREATE TABLE seller_roles (
                    id INTEGER PRIMARY KEY,
                    name TEXT,
                    label TEXT
                );
                CREATE TABLE seller_staff (
                    id INTEGER PRIMARY KEY,
                    company_id INTEGER,
                    user_id INTEGER,
                    seller_role_id INTEGER,
                    invited_by INTEGER,
                    is_active INTEGER,
                    activated_at TEXT,
                    deactivated_at TEXT,
                    created_at TEXT
                );
                CREATE TABLE brands (
                    id INTEGER PRIMARY KEY,
                    company_id INTEGER,
                    name TEXT,
                    status INTEGER,
                    created_at TEXT,
                    updated_at TEXT,
                    user_id INTEGER,
                    mid INTEGER,
                    category_id INTEGER,
                    image TEXT,
                    trademarkno TEXT,
                    file TEXT,
                    type TEXT,
                    adminresponse TEXT
                );
                CREATE TABLE bank_details (
                    id INTEGER PRIMARY KEY,
                    accountholder TEXT,
                    accountno TEXT,
                    bankname TEXT,
                    branch TEXT,
                    ifsc TEXT,
                    isprimary TEXT,
                    user_id INTEGER,
                    status TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    company_id INTEGER
                );
                CREATE TABLE products (
                    id INTEGER PRIMARY KEY,
                    company_id INTEGER,
                    user_id INTEGER,
                    status TEXT
                );
                CREATE TABLE orderdetail (
                    id INTEGER PRIMARY KEY,
                    order_id INTEGER,
                    company_id INTEGER
                );
                CREATE TABLE orders (
                    id INTEGER PRIMARY KEY,
                    orderno TEXT,
                    grandtotal REAL,
                    seller_id INTEGER,
                    user_id INTEGER,
                    created_at TEXT
                );
                CREATE TABLE wallet (id INTEGER PRIMARY KEY, user_id INTEGER);
                CREATE TABLE credits (id INTEGER PRIMARY KEY, user_id INTEGER);
                CREATE TABLE faqs (id INTEGER PRIMARY KEY, user_id INTEGER);
                CREATE TABLE pages (id INTEGER PRIMARY KEY, user_id INTEGER);
                CREATE TABLE tickets (id INTEGER PRIMARY KEY, user_id INTEGER);
                CREATE TABLE shade_cards (id INTEGER PRIMARY KEY, user_id INTEGER);
                CREATE TABLE advertisements (id INTEGER PRIMARY KEY, user_id INTEGER);
                CREATE TABLE company_audit_logs (
                    id INTEGER PRIMARY KEY,
                    company_id INTEGER,
                    actor_name TEXT,
                    actor_role TEXT,
                    action_type TEXT,
                    title TEXT,
                    description TEXT,
                    created_at TEXT
                );

                INSERT INTO main_categories (id, name, title, image, status, sequence)
                VALUES (2, 'Paint & Distemper', 'Paint & Distemper', '', 1, 1);

                INSERT INTO users (id, name, email, created_at, updated_at) VALUES
                (1106, 'Manoram Owner', 'manorampaints@gmail.com', '2026-12-21 08:45:00', '2026-12-21 13:12:00'),
                (1107, 'Sagar Staff Member', 'sagar.staff@manoram.in', '2026-12-21 13:38:00', '2026-12-21 13:38:00');

                INSERT INTO companies (
                    id, name, status, created_at, updated_at, user_id, email, mobile, maincategory_id,
                    gst, gst_legal_name, gst_trade_name, gst_status, gst_taxpayer_type,
                    gst_registration_date, gst_constitution, gst_nature_of_business,
                    gst_state_jurisdiction, gst_central_jurisdiction, gst_einvoice_status,
                    gst_verified_at, gst_provider, gst_address_details,
                    crn, minordervalue, logo, city, state, pincode, address, comission, allow_purchase, restricted_city
                ) VALUES (
                    42, 'Manoram Paints', '1', '2026-12-21 09:02:00', '2026-12-21 13:12:00',
                    1106, 'manorampaints@gmail.com', '9826429465', 2,
                    '23AAFCM6993E1ZB', 'MANORAM PAINTS PRIVATE LIMITED', 'MANORAM PAINTS',
                    'Active', 'Regular', '2018-04-01', 'Private Limited Company',
                    'Manufacturer, Wholesale Business', 'Indore Circle 2', 'Bhopal CGST',
                    'Yes', '2026-12-21 13:00:00', 'sprintverify',
                    '{"full": "Plot 12, Sector B, Sanwer Road, INDORE, MADHYA PRADESH - 452010"}',
                    'CRN123', 9999.0, 'product/manoram.png', 'INDORE', 'MADHYA PRADESH', '452010',
                    'Plot 12, Sector B, Sanwer Road', 33.33, 1, ''
                );

                INSERT INTO seller_roles (id, name, label) VALUES (1, 'seller_manager', 'Branch Manager');
                INSERT INTO seller_staff (id, company_id, user_id, seller_role_id, invited_by, is_active, activated_at, created_at)
                VALUES (10, 42, 1107, 1, 1106, 1, '2026-12-21 14:00:00', '2026-12-21 13:38:00');
                INSERT INTO brands (id, company_id, name, status, user_id, mid, category_id, image, trademarkno, type)
                VALUES (5, 42, 'Manoram Ultra', 1, 1106, 2, 10, '', 'TM9988', 'registered');
        """
        with conn.cursor() as cur:
            for stmt in ddl.split(';'):
                if stmt.strip():
                    cur.execute(stmt.strip())

    def test_sellers_hides_staff_while_company_profile_shows_full_details_and_assignment(self):
        from authentication.models import Notification, User
        from core.models import CompanyAssignment
        from core.services.company_service import is_company_active, update_company_fields_safe

        self._create_hostinger_tables()
        self.assertTrue(is_company_active('1'))
        self.assertTrue(is_company_active('active'))
        self.assertFalse(is_company_active('0'))

        admin_user = User.objects.create_superuser(username='crmadmin', email='admin@crm.in', password='pw', role='admin')
        emp_user = User.objects.create_user(
            username='emp_rohit',
            first_name='Rohit',
            last_name='Sharma',
            email='rohit@crm.in',
            password='pw',
            role='employee',
            is_employee_active=True,
        )

        # 1. CRM Sellers list hides staff (#1107 / Sagar Staff Member) and shows owner (#1106 / Manoram Paints)
        self.client.force_login(admin_user)
        sellers_resp = self.client.get(reverse('app_user_list'))
        self.assertEqual(sellers_resp.status_code, 200)
        sellers_html = sellers_resp.content.decode('utf-8')
        self.assertIn('Manoram Paints', sellers_html)
        self.assertNotIn('Sagar Staff Member', sellers_html)
        self.assertNotIn('#1107', sellers_html)

        # 2. Seller detail Companies tab & Dedicated Company Profile show ALL details + staff member + float commission
        seller_detail_resp = self.client.get(reverse('app_user_detail', args=[1106]))
        self.assertEqual(seller_detail_resp.status_code, 200)
        seller_detail_html = seller_detail_resp.content.decode('utf-8')
        self.assertIn('Paint &amp; Distemper', seller_detail_html)
        self.assertIn('33.33%', seller_detail_html)
        self.assertIn('MANORAM PAINTS PRIVATE LIMITED', seller_detail_html)
        self.assertIn('Sagar Staff Member', seller_detail_html)
        self.assertIn('#1107', seller_detail_html)
        self.assertIn('Branch Manager', seller_detail_html)

        comp_detail_resp = self.client.get(reverse('app_company_detail', args=[42]))
        self.assertEqual(comp_detail_resp.status_code, 200)
        comp_detail_html = comp_detail_resp.content.decode('utf-8')
        self.assertIn('MANORAM PAINTS PRIVATE LIMITED', comp_detail_html)
        self.assertIn('Sagar Staff Member', comp_detail_html)
        self.assertIn('#1107', comp_detail_html)
        self.assertIn('Indore Circle 2', comp_detail_html)

        # 3. Edit company preserves float commission 12.50 without crashing
        ok = update_company_fields_safe(42, {
            'name': 'Manoram Paints',
            'status': '1',
            'allow_purchase': '1',
            'minordervalue': '5000.50',
            'comission': '12.50',
            'maincategory_id': '2',
            'city': 'INDORE',
            'state': 'MADHYA PRADESH',
            'pincode': '452010',
        })
        self.assertTrue(ok)

        # 4. Bulk assign company to CRM employee from Company Management & verify employee portal access
        assign_resp = self.client.post(reverse('app_company_list'), {
            'action': 'bulk_assign_companies',
            'company_ids': ['42'],
            'bulk_assigned_to': str(emp_user.id),
        })
        self.assertEqual(assign_resp.status_code, 302)
        ca = CompanyAssignment.objects.get(company_id=42)
        self.assertEqual(ca.assigned_to_id, emp_user.id)
        self.assertTrue(Notification.objects.filter(recipient=emp_user, url='/employee/companies/42/').exists())

        # 5. Assigned CRM employee sees assigned company & staff but NOT confidential commission
        self.client.force_login(emp_user)
        emp_list = self.client.get(reverse('employee_portal:assigned_company_list'))
        self.assertEqual(emp_list.status_code, 200)
        self.assertIn('Manoram Paints', emp_list.content.decode('utf-8'))

        emp_detail = self.client.get(reverse('employee_portal:assigned_company_detail', args=[42]))
        self.assertEqual(emp_detail.status_code, 200)
        emp_detail_html = emp_detail.content.decode('utf-8')
        self.assertIn('Sagar Staff Member', emp_detail_html)
        self.assertIn('MANORAM PAINTS PRIVATE LIMITED', emp_detail_html)
        self.assertNotIn('12.50%', emp_detail_html)


class PayoutWindowAndRefinedPagesTests(TransactionTestCase):
    databases = {'default', 'hostinger_db'}

    def _seed_tables(self):
        from django.db import connections
        conn = connections['hostinger_db']
        ddl = """
            DROP TABLE IF EXISTS cartattribute;
            DROP TABLE IF EXISTS cart;
            DROP TABLE IF EXISTS product_attributes;
            DROP TABLE IF EXISTS shade_cards;
            DROP TABLE IF EXISTS box_packings;
            DROP TABLE IF EXISTS seller_settlements;
            DROP TABLE IF EXISTS seller_fulfilments;
            DROP TABLE IF EXISTS order_tracks;
            DROP TABLE IF EXISTS bank_details;
            DROP TABLE IF EXISTS customer_addresses;
            DROP TABLE IF EXISTS customeraddress;
            DROP TABLE IF EXISTS customers;
            DROP TABLE IF EXISTS advertisements;
            DROP TABLE IF EXISTS sliders;
            DROP TABLE IF EXISTS categories;
            DROP TABLE IF EXISTS main_categories;
            DROP TABLE IF EXISTS brands;
            DROP TABLE IF EXISTS products;
            DROP TABLE IF EXISTS tickets;
            DROP TABLE IF EXISTS wallet;
            DROP TABLE IF EXISTS faqs;
            DROP TABLE IF EXISTS orders;
            DROP TABLE IF EXISTS companies;
            DROP TABLE IF EXISTS users;

            CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, email TEXT, created_at TEXT, updated_at TEXT);
            CREATE TABLE companies (
                id INTEGER PRIMARY KEY, name TEXT, status TEXT, created_at TEXT, updated_at TEXT,
                user_id INTEGER, email TEXT, mobile TEXT, maincategory_id INTEGER, gst TEXT,
                crn TEXT, minordervalue REAL, photo TEXT, logo TEXT, city TEXT, state TEXT, pincode TEXT,
                comission REAL, restricted_city TEXT
            );
            CREATE TABLE orders (
                id INTEGER PRIMARY KEY, parent_order_id INTEGER, orderno TEXT, grandtotal REAL, netamount REAL,
                taxamount REAL, address TEXT, sellercouponamount REAL, admincouponamount REAL,
                admincoupondetail TEXT, taxdetail TEXT, payment_status TEXT, paid_at TEXT,
                customer_id INTEGER, user_id INTEGER, seller_id INTEGER, created_at TEXT, updated_at TEXT
            );
            CREATE TABLE customers (
                id INTEGER PRIMARY KEY, name TEXT, email TEXT, mobile TEXT, whatsappno TEXT, gstorpan TEXT,
                lastlogin TEXT, password TEXT, type TEXT, status TEXT, remember_token TEXT,
                firebaseid TEXT, location TEXT, followers INTEGER, following INTEGER, image TEXT, otp INTEGER, regby TEXT,
                gst_verified INTEGER, gst_legal_name TEXT, gst_trade_name TEXT, gst_status TEXT,
                gst_taxpayer_type TEXT, gst_registration_date TEXT, gst_constitution TEXT,
                gst_nature_of_business TEXT, gst_state_jurisdiction TEXT, gst_central_jurisdiction TEXT,
                gst_einvoice_status TEXT, gst_address TEXT, gst_address_details TEXT, gst_verified_at TEXT,
                gst_provider TEXT, created_at TEXT, updated_at TEXT
            );
            CREATE TABLE customer_addresses (
                id INTEGER PRIMARY KEY AUTOINCREMENT, customer_id INTEGER, name TEXT, phoneno TEXT,
                landmark1 TEXT, landmark2 TEXT, city TEXT, state TEXT, pincode TEXT, country TEXT,
                location TEXT, identityname TEXT, type TEXT, created_at TEXT, updated_at TEXT
            );
            CREATE TABLE seller_settlements (
                id INTEGER PRIMARY KEY, settlement_ref TEXT, parent_order_id INTEGER, order_id INTEGER,
                seller_user_id INTEGER, company_id INTEGER, gross_order_amount REAL, commission_amount REAL,
                commission_gst_amount REAL, tcs_amount REAL, total_platform_deduction REAL, net_seller_payable REAL,
                seller_invoice_no TEXT, commission_invoice_no TEXT, disputed_hold_amount REAL,
                approved_return_deduction REAL, payable_after_returns REAL, has_active_return INTEGER,
                settlement_status TEXT, hold_until TEXT, dispatched_at TEXT, payout_due_at TEXT,
                payout_reference TEXT, payout_mode TEXT, processed_at TEXT, notes TEXT, bank_snapshot_json TEXT,
                created_at TEXT, updated_at TEXT
            );
            CREATE TABLE seller_fulfilments (id INTEGER PRIMARY KEY, order_id INTEGER, dispatched_at TEXT, seller_invoice_no TEXT, lr_number TEXT);
            CREATE TABLE order_tracks (id INTEGER PRIMARY KEY, order_id INTEGER, created_at TEXT, invoiceno TEXT, lrno TEXT);
            CREATE TABLE bank_details (id INTEGER PRIMARY KEY, user_id INTEGER, bankname TEXT, accountholder TEXT, accountno TEXT, ifsc TEXT, isprimary TEXT);
            CREATE TABLE advertisements (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, content TEXT, file TEXT, user_id INTEGER, status TEXT, sequence INTEGER, screen TEXT, startdate TEXT, enddate TEXT, adminmsg TEXT, created_at TEXT, updated_at TEXT);
            CREATE TABLE sliders (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, image TEXT, status TEXT, screen TEXT,
                placement TEXT, recommended_size TEXT, target_type TEXT, target_id INTEGER, target_label TEXT,
                cta_link TEXT, cta_text TEXT, startdate TEXT, enddate TEXT, starts_at TEXT, ends_at TEXT,
                company_id INTEGER, sequence INTEGER, created_at TEXT, updated_at TEXT
            );
            CREATE TABLE main_categories (id INTEGER PRIMARY KEY, name TEXT, title TEXT, image TEXT, status TEXT, sequence INTEGER, created_at TEXT);
            CREATE TABLE categories (id INTEGER PRIMARY KEY, maincategory_id INTEGER, name TEXT, title TEXT, image TEXT, status TEXT, sequence INTEGER, created_at TEXT);
            CREATE TABLE brands (id INTEGER PRIMARY KEY, company_id INTEGER, name TEXT, status TEXT, mid INTEGER, category_id INTEGER, image TEXT, trademarkno TEXT, type TEXT, adminresponse TEXT, created_at TEXT);
            CREATE TABLE box_packings (id INTEGER PRIMARY KEY, name TEXT, pcs INTEGER);
            CREATE TABLE shade_cards (id INTEGER PRIMARY KEY, name TEXT, hexcode TEXT);
            CREATE TABLE product_attributes (id INTEGER PRIMARY KEY, product_id TEXT, color TEXT, quantity TEXT, oldprice REAL, price REAL);
            CREATE TABLE cart (
                id INTEGER PRIMARY KEY, product_id INTEGER, customer_id INTEGER, createat TEXT, updateat TEXT,
                productname TEXT, company_id INTEGER, brand_id INTEGER, category_id INTEGER, couponbyadmin TEXT, addressid INTEGER
            );
            CREATE TABLE cartattribute (
                id INTEGER PRIMARY KEY, customer_id INTEGER, cart_id INTEGER, product_attributes_id INTEGER,
                qty INTEGER, boxpcs INTEGER, prprice INTEGER, coupon REAL, amntaftrcoupn REAL,
                unitprice REAL, totalprice REAL, couponname TEXT, tax INTEGER, taxamount REAL
            );
            CREATE TABLE products (id INTEGER PRIMARY KEY, name TEXT, image TEXT, hsn_code TEXT, maincategory_id INTEGER, category_id INTEGER, brand_id INTEGER, company_id INTEGER, user_id INTEGER, status TEXT);
            CREATE TABLE tickets (id INTEGER PRIMARY KEY, topic TEXT, msg TEXT, adminmsg TEXT, user_id INTEGER, status TEXT, created_at TEXT, updated_at TEXT);
            CREATE TABLE wallet (id INTEGER PRIMARY KEY, user_id INTEGER, order_id INTEGER, orderno TEXT, value TEXT, commission REAL, refundtobuyer REAL, debit REAL, credit REAL, balance REAL, addby TEXT, msg TEXT, created_at TEXT, updated_at TEXT, creditcreated TEXT);
            CREATE TABLE faqs (id INTEGER PRIMARY KEY, question TEXT, answer TEXT, status TEXT, created_at TEXT, updated_at TEXT);

            INSERT INTO users (id, name, email) VALUES (10, 'Malak Owner', 'malak@test.in');
            INSERT INTO companies (id, name, status, user_id, maincategory_id, minordervalue, comission) VALUES (5, 'Malak Paints', '1', 10, 1, 1000, 10);
            INSERT INTO orders (id, orderno, grandtotal, netamount, taxamount, payment_status, customer_id, user_id, created_at) VALUES
                (201, 'AF2026120101', 1180.0, 1000.0, 180.0, 'Paid', 1102, 10, '2026-12-01 10:00:00'),
                (202, 'AF2026121502', 590.0, 500.0, 90.0, 'Paid', 1102, 10, '2026-12-15 10:00:00');
            INSERT INTO customers (
                id, name, email, mobile, whatsappno, gstorpan, gst_verified, gst_legal_name,
                gst_trade_name, gst_status, gst_taxpayer_type, gst_registration_date,
                gst_address, gst_address_details, gst_verified_at, gst_provider, created_at
            ) VALUES (
                1102, 'Jai Maa Shantosi Soap centre', 'patelarun1413@gmail.com', '7623847471', '7623847471',
                '23AAACA3622K1ZV', 1, 'JAI MAA SHANTOSI TRADERS', 'Jai Maa Shantosi Soap centre',
                'Active', 'Regular', '2021-06-01', 'INDORE, MP - 452010',
                '{"full": "INDORE, MP - 452010", "city": "INDORE", "pincode": "452010"}',
                '2026-12-22 10:00:00', 'sprintverify', '2026-12-21 14:32:00'
            );
            INSERT INTO bank_details (id, user_id, bankname, accountholder, accountno, ifsc, isprimary) VALUES
                (1, 10, 'HDFC Bank', 'Malak Paints', '502000123456', 'HDFC0001234', '1');
            INSERT INTO seller_settlements (
                id, settlement_ref, parent_order_id, order_id, seller_user_id, company_id,
                gross_order_amount, commission_amount, commission_gst_amount, tcs_amount, total_platform_deduction,
                net_seller_payable, seller_invoice_no, commission_invoice_no, disputed_hold_amount,
                approved_return_deduction, payable_after_returns, has_active_return, settlement_status,
                dispatched_at, payout_due_at, created_at, updated_at
            ) VALUES
                (1, 'SETTLE-2026-MATURED1', 201, 201, 10, 5, 1180.0, 100.0, 18.0, 5.0, 123.0, 1057.0, 'INV-201', 'COMM-201', 0, 0, 1057.0, 0, 'on_hold', '2026-12-01 00:00:00', '2026-12-22 00:00:00', '2026-12-01 00:00:00', '2026-12-01 00:00:00'),
                (2, 'SETTLE-2026-ACTIVE21', 202, 202, 10, 5, 590.0, 50.0, 9.0, 2.5, 61.5, 528.5, 'INV-202', 'COMM-202', 0, 0, 528.5, 0, 'on_hold', '2026-12-18 00:00:00', '2027-01-08 00:00:00', '2026-12-18 00:00:00', '2026-12-18 00:00:00');
            INSERT INTO main_categories (id, name, title, image, status, sequence) VALUES (1, 'Chemicals', 'Industrial', '', '1', 1);
            INSERT INTO categories (id, maincategory_id, name, title, image, status, sequence) VALUES (6, 1, 'Solvents', 'Cleaners', '', '1', 1);
            INSERT INTO advertisements (id, name, content, file, user_id, status, sequence, screen, startdate, enddate) VALUES
                (6, 'Goyal Promo', '6', 'banners/goyal.png', 10, '1', 1, 'CategoryScreen', '2026-06-23', '2026-12-30');
            INSERT INTO sliders (id, title, image, status, screen, startdate, enddate, company_id) VALUES
                (3, 'Malak Slider', 'sliders/m.png', '1', 'Home', '2026-06-23', '2026-12-30', 5);
            INSERT INTO brands (id, company_id, name, status, mid, category_id, image, trademarkno, type) VALUES
                (7, 5, 'Malak Silk', '1', 1, 6, '', '', '');
            INSERT INTO products (id, name, image, hsn_code, maincategory_id, category_id, brand_id, company_id, user_id, status)
            VALUES (99, 'Malak Royal Distemper', 'product/royal.png', '32091010', 1, 6, 7, 5, 10, '1');
            INSERT INTO box_packings (id, name, pcs) VALUES (15, '1 Ltr Jar', 6);
            INSERT INTO shade_cards (id, name, hexcode) VALUES (21, 'Signal Red', '#E11D48');
            INSERT INTO product_attributes (id, product_id, color, quantity, oldprice, price) VALUES (301, '99', '21', '15', 220.0, 200.0);
            INSERT INTO cart (id, product_id, customer_id, createat, updateat, productname, company_id, brand_id, category_id, addressid)
            VALUES (501, 99, 1102, '2026-12-23 11:00:00', '2026-12-23 11:30:00', 'Malak Royal Distemper', 5, 7, 6, 0);
            INSERT INTO cartattribute (id, customer_id, cart_id, product_attributes_id, qty, boxpcs, prprice, coupon, amntaftrcoupn, unitprice, totalprice, couponname, tax, taxamount)
            VALUES (601, 1102, 501, 301, 2, 6, 200, 0.0, 200.0, 200.0, 472.0, '', 18, 72.0);
            INSERT INTO tickets (id, topic, msg, adminmsg, user_id, status, created_at) VALUES (12, 'Dispatch Query', 'When will LR update?', '', 10, 'Open', '2026-12-22 09:00:00');
            INSERT INTO wallet (id, user_id, order_id, orderno, value, commission, refundtobuyer, debit, credit, balance, addby, msg, created_at) VALUES
                (4, 10, 201, 'AF2026120101', '1057', 100, 0, 0, 1057, 1057, 'System', 'Order Payout Credit', '2026-12-22 09:30:00');
            INSERT INTO faqs (id, question, answer, status, updated_at) VALUES (8, 'How fast is payout?', '21 days from dispatch.', '1', '2026-12-22 09:30:00');
        """
        with conn.cursor() as cur:
            for stmt in ddl.split(';'):
                if stmt.strip():
                    cur.execute(stmt.strip())

    def test_payout_window_and_refined_crm_pages(self):
        from datetime import datetime, timezone as dt_utc
        from authentication.models import User
        from core.models import Customer, TicketInternalNote
        from core.services.settlement_window_service import fetch_settlements_with_21d_window, sync_21day_eligibility_crm

        self._seed_tables()
        admin_user = User.objects.create_superuser(username='crmadmin2', email='admin2@crm.in', password='pw', role='admin')
        emp_user = User.objects.create_user(username='emp2', first_name='Neha', last_name='Patel', email='neha@crm.in', password='pw', role='employee', is_employee_active=True)

        fixed_now = datetime(2026, 12, 23, 12, 0, tzinfo=dt_utc.utc)
        promoted = sync_21day_eligibility_crm(now_dt=fixed_now)
        self.assertEqual(promoted, 1)

        rows, summary = fetch_settlements_with_21d_window(now_dt=fixed_now)
        self.assertEqual(len(rows), 2)
        self.assertEqual(summary['ready_21_count'], 1)
        self.assertEqual(summary['in_window_count'], 1)
        self.assertAlmostEqual(summary['ready_21_amount'], 1057.0)

        self.client.force_login(admin_user)

        # 1. 21-Day Payout Window Dashboard, update UTR, and CSV Export
        pw_resp = self.client.get(reverse('payout_window_dashboard'))
        self.assertEqual(pw_resp.status_code, 200)
        pw_html = pw_resp.content.decode('utf-8')
        self.assertIn('SETTLE-2026-MATURED1', pw_html)
        self.assertIn('HDFC0001234', pw_html)

        upd_resp = self.client.post(reverse('payout_window_dashboard'), {
            'action': 'update_settlement_status',
            'settlement_id': '1',
            'settlement_status': 'completed',
            'payout_mode': 'NEFT/IMPS',
            'payout_reference': 'UTR99887766',
        })
        self.assertEqual(upd_resp.status_code, 302)

        csv_resp = self.client.get(reverse('payout_window_export_csv'))
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn('UTR99887766', csv_resp.content.decode('utf-8'))

        # 2. App Buyers List, Bulk Assign, & Extended Buyer Profile
        buyers_resp = self.client.get(reverse('app_customer_list') + '?gst_status=verified')
        self.assertEqual(buyers_resp.status_code, 200)
        buyers_html = buyers_resp.content.decode('utf-8')
        self.assertIn('Jai Maa Shantosi Soap centre', buyers_html)
        self.assertIn('2 Orders', buyers_html)
        self.assertIn('In Cart: 1', buyers_html)
        self.assertIn('472.00', buyers_html)

        bulk_buyer_assign = self.client.post(reverse('app_customer_list'), {
            'action': 'bulk_assign_buyers',
            'customer_ids': ['1102'],
            'bulk_assigned_to': str(emp_user.id),
        })
        self.assertEqual(bulk_buyer_assign.status_code, 302)
        self.assertTrue(Customer.objects.filter(phone='7623847471', assigned_to=emp_user).exists())

        buyer_detail = self.client.get(reverse('app_customer_detail', args=[1102]))
        self.assertEqual(buyer_detail.status_code, 200)
        bd_html = buyer_detail.content.decode('utf-8')
        self.assertIn('JAI MAA SHANTOSI TRADERS', bd_html)
        self.assertIn('Malak Royal Distemper', bd_html)
        self.assertIn('Signal Red', bd_html)
        self.assertIn('1 Ltr Jar', bd_html)
        self.assertIn('472.00', bd_html)

        add_addr = self.client.post(reverse('app_customer_detail', args=[1102]), {
            'action': 'add_address',
            'name': 'Jai Maa Dispatch',
            'phoneno': '7623847471',
            'landmark1': 'Plot 5',
            'city': 'INDORE',
            'state': 'MP',
            'pincode': '452010',
        })
        self.assertEqual(add_addr.status_code, 302)

        # 3. Unified Banners & Sliders (Admin Panel Parity), Brands, Categories, Tickets, Wallet, FAQs
        banners_resp = self.client.get(reverse('banner_list') + '?status=1')
        self.assertEqual(banners_resp.status_code, 200)
        b_html = banners_resp.content.decode('utf-8')
        self.assertIn('Goyal Promo', b_html)
        self.assertIn('Malak Slider', b_html)
        self.assertIn('Slot 1: Starting Hero Slider', b_html)

        # Create Slot 2 Below Top Products Banner with CTA Link Generator
        create_slider_resp = self.client.post(reverse('banner_list'), {
            'action': 'create_slider',
            'placement': 'below_top_products',
            'title': 'Factory Deal Banner',
            'sequence': '2',
            'image': 'silder/deal.png',
            'status': 'Active',
            'target_type': 'company',
            'target_id': '5',
            'cta_text': 'Explore Factory',
        })
        self.assertEqual(create_slider_resp.status_code, 302)

        after_create = self.client.get(reverse('slider_list')).content.decode('utf-8')
        self.assertIn('Factory Deal Banner', after_create)
        self.assertIn('1200 × 360 px', after_create)
        self.assertIn('apnifactory://company/5', after_create)
        self.assertIn('Below Top Products', after_create)

        slider_seq = self.client.post(reverse('banner_list'), {'action': 'update_slider_sequence', 'slider_id': '3', 'sequence': '5'})
        self.assertEqual(slider_seq.status_code, 302)

        slider_toggle = self.client.post(reverse('banner_list'), {'action': 'toggle_slider_status', 'slider_id': '3'})
        self.assertEqual(slider_toggle.status_code, 302)

        banner_toggle = self.client.post(reverse('banner_list'), {'action': 'toggle_status', 'banner_id': '6'})
        self.assertEqual(banner_toggle.status_code, 302)

        brands_resp = self.client.get(reverse('app_brand_list'))
        self.assertEqual(brands_resp.status_code, 200)
        brands_html = brands_resp.content.decode('utf-8')
        self.assertIn('Malak Silk', brands_html)
        self.assertIn('Unregistered', brands_html)

        brand_toggle = self.client.post(reverse('app_brand_list'), {'action': 'toggle_status', 'brand_id': '7'})
        self.assertEqual(brand_toggle.status_code, 302)

        cat_resp = self.client.get(reverse('app_category_list'))
        self.assertEqual(cat_resp.status_code, 200)
        self.assertIn('Chemicals', cat_resp.content.decode('utf-8'))

        ticket_post = self.client.post(reverse('app_ticket_list'), {
            'action': 'reply_ticket',
            'ticket_id': '12',
            'status': 'Closed',
            'adminmsg': 'LR 5566 shared',
            'internal_note': 'Called transporter',
        })
        self.assertEqual(ticket_post.status_code, 302)
        self.assertTrue(TicketInternalNote.objects.filter(ticket_id=12, note='Called transporter').exists())

        wallet_resp = self.client.get(reverse('app_wallet_list'))
        self.assertEqual(wallet_resp.status_code, 200)
        self.assertIn('1057.00', wallet_resp.content.decode('utf-8'))

        faq_resp = self.client.get(reverse('app_faq_list'))
        self.assertEqual(faq_resp.status_code, 200)
        self.assertIn('How fast is payout?', faq_resp.content.decode('utf-8'))


class MobileGstCheckHardeningTest(TestCase):
    def test_missing_secret_returns_clean_error_instead_of_jsondecodeerror(self):
        from django.test import override_settings
        from core.mobile_api_utils import verify_gst_for_mobile

        with override_settings(GST_SECRET_KEY=''):
            ok, data, err = verify_gst_for_mobile('23AAHCH5310E1Z5')

        self.assertFalse(ok)
        self.assertEqual(data, {})
        self.assertIn('GST_SECRET_KEY', err)
        self.assertNotIn('Expecting value', err)

    def test_html_403_and_empty_body_return_actionable_error_and_send_authorisedkey(self):
        from unittest.mock import MagicMock, patch
        from django.test import override_settings
        from core.mobile_api_utils import verify_gst_for_mobile

        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.text = '<html><head><title>403 Forbidden</title></head><body><h1>403 Forbidden</h1></body></html>'
        mock_resp.json.side_effect = ValueError('Expecting value: line 1 column 1 (char 0)')

        with override_settings(GST_SECRET_KEY='test-secret', GST_AUTHORISED_KEY='auth-key-123'):
            with patch('core.mobile_api_utils.requests.post', return_value=mock_resp) as mock_post:
                ok, data, err = verify_gst_for_mobile('23aahch5310e1z5')

        self.assertFalse(ok)
        self.assertIn('403', err)
        self.assertNotIn('Expecting value', err)
        sent_headers = mock_post.call_args.kwargs['headers']
        self.assertEqual(sent_headers['authorisedkey'], 'auth-key-123')
        self.assertEqual(sent_headers['User-Agent'], 'CORP00002370')
        self.assertEqual(mock_post.call_args.kwargs['json']['id_number'], '23AAHCH5310E1Z5')

    def test_normalizes_gstn_pradr_response_cleanly(self):
        from unittest.mock import MagicMock, patch
        from django.test import override_settings
        from core.mobile_api_utils import verify_gst_for_mobile

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = '{"status": true}'
        mock_resp.json.return_value = {
            'status': True,
            'data': {
                'gstin': '23AAHCH5310E1Z5',
                'lgnm': 'H BOSE TEST PRIVATE LIMITED',
                'tradeNam': 'H BOSE PAINTS',
                'sts': 'Active',
                'dty': 'Regular',
                'rgdt': '01/04/2021',
                'ctb': 'Private Limited Company',
                'nba': ['Wholesale Business', 'Retail Business'],
                'pradr': {
                    'adr': '12 MG Road, Indore, Madhya Pradesh, 452001',
                    'addr': {
                        'bno': '12',
                        'st': 'MG Road',
                        'dst': 'Indore',
                        'stcd': 'Madhya Pradesh',
                        'pncd': '452001',
                    },
                },
            },
        }

        with override_settings(GST_SECRET_KEY='test-secret', GST_AUTHORISED_KEY='auth-key-123'):
            with patch('core.mobile_api_utils.requests.post', return_value=mock_resp):
                ok, data, err = verify_gst_for_mobile('23AAHCH5310E1Z5')

        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(data['legal_name'], 'H BOSE TEST PRIVATE LIMITED')
        self.assertEqual(data['trade_name'], 'H BOSE PAINTS')
        self.assertEqual(data['address']['city'], 'Indore')
        self.assertEqual(data['address']['state'], 'Madhya Pradesh')
        self.assertEqual(data['address']['pincode'], '452001')
        self.assertEqual(data['nature_of_business'], 'Wholesale Business, Retail Business')

    def test_falls_back_to_gstincheck_when_sprintverify_returns_403(self):
        from unittest.mock import MagicMock, patch
        from django.test import override_settings
        from core.mobile_api_utils import verify_gst_for_mobile, is_valid_gstin_checksum

        self.assertTrue(is_valid_gstin_checksum('23BPYPV2986L1ZO'))
        self.assertTrue(is_valid_gstin_checksum('23AAFCM6993E1ZB'))

        sv_403 = MagicMock(status_code=403, text='<html>403 Forbidden</html>')
        sv_403.json.side_effect = ValueError('Expecting value: line 1 column 1 (char 0)')

        gc_ok = MagicMock(status_code=200, text='{}')
        gc_ok.json.return_value = {
            'flag': True,
            'data': {
                'gstin': '23BPYPV2986L1ZO',
                'lgnm': 'BHARAT PIPES PRIVATE LIMITED',
                'tradeNam': 'BHARAT PIPES',
                'sts': 'Active',
                'dty': 'Regular',
                'rgdt': '12/05/2020',
                'ctb': 'Private Limited Company',
                'pradr': {
                    'adr': 'Plot 9, Sector C, Indore, Madhya Pradesh, 452015',
                    'addr': {'dst': 'Indore', 'stcd': 'Madhya Pradesh', 'pncd': '452015'},
                },
            },
        }

        with override_settings(
            GST_SECRET_KEY='test-secret',
            GST_AUTHORISED_KEY='auth-key-123',
            GSTINCHECK_API_KEY='gc-key-999',
        ):
            with patch('core.mobile_api_utils.requests.post', return_value=sv_403), \
                 patch('core.mobile_api_utils.requests.get', return_value=gc_ok) as mock_get:
                ok, data, err = verify_gst_for_mobile('23BPYPV2986L1ZO')

        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(data['provider'], 'crm_gstincheck')
        self.assertEqual(data['legal_name'], 'BHARAT PIPES PRIVATE LIMITED')
        self.assertEqual(data['constitution_of_business'], 'Private Limited Company')
        self.assertIn('/gc-key-999/23BPYPV2986L1ZO', mock_get.call_args.args[0])
