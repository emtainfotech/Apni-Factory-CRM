import json
from unittest.mock import patch
from django.test import TestCase
from django.urls import reverse

from authentication.models import User
from core.services.hostinger_utils import SchemaSafeRow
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
