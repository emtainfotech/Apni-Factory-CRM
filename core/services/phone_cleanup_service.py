from collections import defaultdict
from django.db import transaction, IntegrityError
from django.db.models import Count
from core.services.phone_utils import normalize_indian_phone_10, is_valid_10_digit_phone

_STATUS_RANK = {
    'customer': 5,
    'prospect': 4,
    'lead': 3,
    'inactive': 2,
    'lost': 1,
}


def _clean_placeholder(val):
    if not val:
        return ''
    s = str(val).strip()
    if s.lower() in ('none', 'null', 'undefined', '-', '--', 'n/a'):
        return ''
    return s


def _score_customer_for_primary(c, call_counts, order_counts, invoice_counts, chat_counts, target_phone10):
    score = 0
    if c.phone == target_phone10:
        score += 20
    if c.assigned_to_id:
        score += 15
    if c.is_gst_verified:
        score += 10
    elif _clean_placeholder(c.gst_number):
        score += 5
    score += _STATUS_RANK.get(c.status, 0) * 3
    score += call_counts.get(c.id, 0) * 4
    score += chat_counts.get(c.id, 0) * 3
    score += order_counts.get(c.id, 0) * 5
    score += invoice_counts.get(c.id, 0) * 5
    if _clean_placeholder(c.company_name):
        score += 2
    if _clean_placeholder(c.first_name):
        score += 2
    return (score, -c.id)


def _merge_customer_folders(dup_customer, primary_customer):
    from core.models import CustomerFolder, CustomerFile

    def _move_folder(folder, target_parent):
        conflict = CustomerFolder.objects.filter(
            customer=primary_customer,
            parent=target_parent,
            name=folder.name,
        ).first()
        if conflict:
            CustomerFile.objects.filter(folder=folder).update(folder=conflict)
            for sub in list(folder.subfolders.all()):
                _move_folder(sub, conflict)
            folder.delete()
        else:
            folder.customer = primary_customer
            folder.parent = target_parent
            folder.save(update_fields=['customer', 'parent'])

    root_folders = list(CustomerFolder.objects.filter(customer=dup_customer, parent__isnull=True))
    for rf in root_folders:
        _move_folder(rf, None)

    # Reassign any leftover nested folders whose parent already pointed elsewhere
    for leftover in list(CustomerFolder.objects.filter(customer=dup_customer)):
        _move_folder(leftover, leftover.parent if leftover.parent and leftover.parent.customer_id == primary_customer.id else None)


def _merge_single_duplicate_group(norm10, group_ids, call_counts, order_counts, invoice_counts, chat_counts):
    from core.models import (
        Customer, WhatsAppLead, WhatsAppChat, ScheduledAppointment,
        CustomerPreference, Order, CallLog, CustomerActivityLog,
        Invoice, Transaction, LeadReassignmentRequest,
    )

    with transaction.atomic():
        members = list(
            Customer.objects.select_related('assigned_to', 'created_by')
            .filter(id__in=group_ids)
        )
        if len(members) <= 1:
            return 0

        members.sort(
            key=lambda c: _score_customer_for_primary(
                c, call_counts, order_counts, invoice_counts, chat_counts, norm10
            ),
            reverse=True,
        )
        primary = members[0]
        duplicates = members[1:]

        primary_wa = WhatsAppLead.objects.filter(customer=primary).first()
        primary_pref = CustomerPreference.objects.filter(customer=primary).first()

        merged_owners = []
        if primary.assigned_to:
            merged_owners.append(primary.assigned_to.get_full_name() or primary.assigned_to.username)

        notes_chunks = []
        if _clean_placeholder(primary.notes):
            notes_chunks.append(_clean_placeholder(primary.notes))

        for dup in duplicates:
            dup_owner = (
                (dup.assigned_to.get_full_name() or dup.assigned_to.username)
                if dup.assigned_to else 'Unassigned'
            )
            if dup.assigned_to and dup_owner not in merged_owners:
                merged_owners.append(dup_owner)

            # Fill missing scalar profile data into primary
            for field in ('first_name', 'last_name', 'company_name', 'gst_number', 'address', 'city', 'state', 'pincode'):
                if not _clean_placeholder(getattr(primary, field)) and _clean_placeholder(getattr(dup, field)):
                    setattr(primary, field, _clean_placeholder(getattr(dup, field)))

            if not primary.email and dup.email:
                primary.email = dup.email
            if not primary.assigned_to_id and dup.assigned_to_id:
                primary.assigned_to_id = dup.assigned_to_id
            if not primary.created_by_id and dup.created_by_id:
                primary.created_by_id = dup.created_by_id
            if dup.is_gst_verified and not primary.is_gst_verified:
                primary.is_gst_verified = True
            if _STATUS_RANK.get(dup.status, 0) > _STATUS_RANK.get(primary.status, 0):
                primary.status = dup.status

            if not normalize_indian_phone_10(primary.whatsapp_number):
                dup_wa10 = normalize_indian_phone_10(dup.whatsapp_number) or normalize_indian_phone_10(dup.phone)
                if is_valid_10_digit_phone(dup_wa10):
                    primary.whatsapp_number = dup_wa10

            dup_notes = _clean_placeholder(dup.notes)
            if dup_notes and dup_notes not in '\n'.join(notes_chunks):
                notes_chunks.append(f"[Merged from #{dup.id} ({dup.phone}, Owner: {dup_owner})]: {dup_notes}")

            # Reassign all OneToMany relationships
            CallLog.objects.filter(customer=dup).update(customer=primary)
            CustomerActivityLog.objects.filter(customer=dup).update(customer=primary)
            WhatsAppChat.objects.filter(customer=dup).update(customer=primary)
            ScheduledAppointment.objects.filter(customer=dup).update(customer=primary)
            Order.objects.filter(customer=dup).update(customer=primary)
            Invoice.objects.filter(customer=dup).update(customer=primary)
            Transaction.objects.filter(customer=dup).update(customer=primary)
            LeadReassignmentRequest.objects.filter(customer=dup).update(customer=primary)
            _merge_customer_folders(dup, primary)

            # Handle OneToOne: WhatsAppLead
            dup_wa = WhatsAppLead.objects.filter(customer=dup).first()
            if dup_wa:
                if primary_wa is None:
                    dup_wa.customer = primary
                    dup_wa.save(update_fields=['customer'])
                    primary_wa = dup_wa
                else:
                    if dup_wa.needs_human and not primary_wa.needs_human:
                        primary_wa.needs_human = True
                        primary_wa.save(update_fields=['needs_human'])
                    dup_wa.customer = None
                    dup_wa.save(update_fields=['customer'])

            # Handle OneToOne: CustomerPreference
            dup_pref = CustomerPreference.objects.filter(customer=dup).first()
            if dup_pref:
                if primary_pref is None:
                    dup_pref.customer = primary
                    dup_pref.save(update_fields=['customer'])
                    primary_pref = dup_pref
                else:
                    dup_pref.delete()

            CustomerActivityLog.objects.create(
                customer=primary,
                employee=dup.assigned_to or dup.created_by or primary.assigned_to,
                action="Duplicate Contact Merged",
                description=(
                    f"Merged duplicate record #{dup.id} (Phone: {dup.phone}, Owner: {dup_owner}) "
                    f"into unified 10-digit number {norm10}."
                ),
            )

            dup.delete()

        # Now duplicates are deleted, safe to update primary's normalized phone & fields
        primary.phone = norm10
        wa10 = normalize_indian_phone_10(primary.whatsapp_number)
        if is_valid_10_digit_phone(wa10):
            primary.whatsapp_number = wa10
        primary.notes = '\n'.join(notes_chunks)
        primary.save()

        return len(duplicates)


def normalize_and_merge_duplicate_customers(dry_run=False):
    """
    1. Groups all Customers by normalized 10-digit phone number (stripping leading 0 / 91 / +91).
    2. Merges duplicate groups into a single Customer record while preserving every CallLog,
       remark, activity, WhatsApp chat, order, invoice, transaction, appointment, and document.
    3. Normalizes remaining single Customers' phone and whatsapp_number to clean 10 digits.
    """
    from core.models import Customer, CallLog, Order, Invoice, WhatsAppChat

    rows = list(Customer.objects.values_list('id', 'phone', 'whatsapp_number'))
    groups = defaultdict(list)

    for cid, raw_phone, raw_wa in rows:
        norm = normalize_indian_phone_10(raw_phone)
        if is_valid_10_digit_phone(norm):
            groups[norm].append(cid)

    dup_groups = {k: v for k, v in groups.items() if len(v) > 1}

    stats = {
        'total_scanned': len(rows),
        'duplicate_groups': len(dup_groups),
        'duplicates_merged': 0,
        'phones_normalized': 0,
        'whatsapp_normalized': 0,
    }

    if dry_run:
        stats['duplicates_merged'] = sum(len(v) - 1 for v in dup_groups.values())
        for cid, raw_phone, raw_wa in rows:
            n_p = normalize_indian_phone_10(raw_phone)
            if n_p and n_p != (raw_phone or ''):
                stats['phones_normalized'] += 1
            n_wa = normalize_indian_phone_10(raw_wa)
            if raw_wa and n_wa and n_wa != raw_wa:
                stats['whatsapp_normalized'] += 1
        return stats

    if dup_groups:
        dup_ids_all = [cid for ids in dup_groups.values() for cid in ids]
        call_counts = dict(CallLog.objects.filter(customer_id__in=dup_ids_all).values_list('customer_id').annotate(c=Count('id')))
        order_counts = dict(Order.objects.filter(customer_id__in=dup_ids_all).values_list('customer_id').annotate(c=Count('id')))
        invoice_counts = dict(Invoice.objects.filter(customer_id__in=dup_ids_all).values_list('customer_id').annotate(c=Count('id')))
        chat_counts = dict(WhatsAppChat.objects.filter(customer_id__in=dup_ids_all).values_list('customer_id').annotate(c=Count('id')))

        for norm10, group_ids in dup_groups.items():
            stats['duplicates_merged'] += _merge_single_duplicate_group(
                norm10, group_ids, call_counts, order_counts, invoice_counts, chat_counts
            )

    # Normalize all remaining non-10-digit phones and whatsapp_numbers
    to_update = []
    for cust in Customer.objects.all().iterator(chunk_size=1000):
        changed = False
        norm_p = normalize_indian_phone_10(cust.phone)
        if norm_p and norm_p != (cust.phone or ''):
            cust.phone = norm_p
            changed = True
            stats['phones_normalized'] += 1

        if cust.whatsapp_number:
            norm_wa = normalize_indian_phone_10(cust.whatsapp_number)
            if norm_wa and norm_wa != cust.whatsapp_number:
                cust.whatsapp_number = norm_wa
                changed = True
                stats['whatsapp_normalized'] += 1

        if changed:
            to_update.append(cust)
            if len(to_update) >= 500:
                _flush_bulk_phone_updates(to_update)
                to_update = []

    if to_update:
        _flush_bulk_phone_updates(to_update)

    return stats


def _flush_bulk_phone_updates(objs):
    from core.models import Customer
    try:
        Customer.objects.bulk_update(objs, ['phone', 'whatsapp_number'])
    except IntegrityError:
        for obj in objs:
            try:
                Customer.objects.filter(pk=obj.pk).update(
                    phone=obj.phone,
                    whatsapp_number=obj.whatsapp_number,
                )
            except IntegrityError:
                pass
