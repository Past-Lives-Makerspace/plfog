from django.urls import path

from . import views

urlpatterns = [
    path("payment-method/setup/", views.setup_payment_method, name="billing_setup_payment_method"),
    path("api/setup-intent/", views.create_setup_intent_api, name="billing_create_setup_intent"),
    path("payment-method/confirm/", views.confirm_setup, name="billing_confirm_setup"),
    path("payment-method/remove/", views.remove_payment_method, name="billing_remove_payment_method"),
    path("webhooks/stripe/", views.stripe_webhook, name="billing_stripe_webhook"),
    path("webhooks/eventbrite/<str:secret>/", views.eventbrite_webhook, name="billing_eventbrite_webhook"),
    path("payouts/start/", views.payouts_start, name="billing_payouts_start"),
    path("payouts/return/", views.payouts_return, name="billing_payouts_return"),
    path("payouts/dashboard/", views.payouts_dashboard, name="billing_payouts_dashboard"),
    path("admin/dashboard/", views.admin_tab_dashboard, name="billing_admin_dashboard"),
    path("admin/add-entry/", views.admin_add_tab_entry, name="billing_admin_add_entry"),
    path("admin/save-settings/", views.billing_admin_save_settings, name="billing_admin_save_settings"),
    path("admin/retry-charge/<int:charge_pk>/", views.billing_admin_retry_charge, name="billing_admin_retry_charge"),
    path("admin/tab/<int:tab_pk>/detail/", views.billing_admin_tab_detail_api, name="billing_admin_tab_detail_api"),
    path("admin/payments/table/", views.billing_admin_payments_table, name="billing_admin_payments_table"),
    path("admin/payments/export/csv/", views.admin_payments_csv, name="billing_admin_payments_csv"),
    path(
        "admin/refunds/<int:refund_pk>/retry/",
        views.payment_refund_retry,
        name="billing_payment_refund_retry",
    ),
    path(
        "admin/orientations/<int:booking_pk>/refund/form/",
        views.payment_orientation_refund_form,
        name="billing_orientation_refund_form",
    ),
    path(
        "admin/orientations/<int:booking_pk>/refund/",
        views.payment_orientation_refund,
        name="billing_orientation_refund",
    ),
    path(
        "admin/reservations/<int:reservation_pk>/refund/form/",
        views.payment_reservation_refund_form,
        name="billing_reservation_refund_form",
    ),
    path(
        "admin/reservations/<int:reservation_pk>/refund/",
        views.payment_reservation_refund,
        name="billing_reservation_refund",
    ),
    path(
        "admin/late-fees/<int:fee_pk>/refund/form/",
        views.payment_late_fee_refund_form,
        name="billing_late_fee_refund_form",
    ),
    path(
        "admin/late-fees/<int:fee_pk>/refund/",
        views.payment_late_fee_refund,
        name="billing_late_fee_refund",
    ),
    path(
        "admin/gift-certificates/<int:certificate_pk>/resend/form/",
        views.certificate_resend_form,
        name="billing_certificate_resend_form",
    ),
    path(
        "admin/gift-certificates/<int:certificate_pk>/resend/",
        views.certificate_resend,
        name="billing_certificate_resend",
    ),
    path("admin/reports/", views.admin_reports, name="billing_admin_reports"),
    path("admin/reports/export/csv/", views.admin_reports_csv, name="billing_admin_reports_csv"),
    # --- Reconciliation (admin-only) ---
    path("admin/transactions/table/", views.transactions_table, name="billing_admin_transactions_table"),
    path("admin/transactions/export/csv/", views.admin_transactions_csv, name="billing_admin_transactions_csv"),
    path("admin/transactions/<str:kind>/<int:pk>/", views.transaction_detail, name="billing_transaction"),
    path("admin/transactions/<str:kind>/<int:pk>/pane/", views.transaction_pane, name="billing_transaction_pane"),
    path("admin/transactions/<str:kind>/<int:pk>/print/", views.transaction_print, name="billing_transaction_print"),
    path("admin/statements/<str:recipient>/", views.statement_detail, name="billing_statement"),
    path("admin/statements/<str:recipient>/pane/", views.statement_pane, name="billing_statement_pane"),
    path("admin/statements/<str:recipient>/print/", views.statement_print, name="billing_statement_print"),
    path("admin/credits/table/", views.credits_table, name="billing_admin_credits_table"),
    path("admin/reconciliation/table/", views.reconciliation_table, name="billing_admin_reconciliation_table"),
    path(
        "admin/reconciliation/export/csv/",
        views.admin_reconciliation_csv,
        name="billing_admin_reconciliation_csv",
    ),
    path("admin/reconciliation/print/", views.reconciliation_print, name="billing_admin_reconciliation_print"),
    path(
        "admin/reconciliation/settings/save/",
        views.billing_admin_save_reconciliation_settings,
        name="billing_admin_save_reconciliation_settings",
    ),
    path(
        "admin/reconciliation/adjust/<str:source_kind>/<int:source_pk>/form/",
        views.reconciliation_adjust_form,
        name="billing_reconciliation_adjust_form",
    ),
    path(
        "admin/reconciliation/adjust/<str:source_kind>/<int:source_pk>/",
        views.reconciliation_adjust,
        name="billing_reconciliation_adjust",
    ),
    path(
        "admin/reconciliation/clear/<str:source_kind>/<int:source_pk>/",
        views.reconciliation_clear,
        name="billing_reconciliation_clear",
    ),
    path(
        "admin/reconciliation/paid-by-hand/<str:source_kind>/<int:source_pk>/",
        views.reconciliation_mark_paid,
        name="billing_reconciliation_mark_paid",
    ),
    path(
        "admin/reconciliation/paid-by-hand/<str:source_kind>/<int:source_pk>/undo/",
        views.reconciliation_undo_paid,
        name="billing_reconciliation_undo_paid",
    ),
    path(
        "admin/reconciliation/paid-by-hand/row/<str:recipient_kind>/<int:member_pk>/",
        views.reconciliation_mark_row_paid,
        name="billing_reconciliation_mark_row_paid",
    ),
    path(
        "admin/reconciliation/tour-credit/<int:credit_pk>/",
        views.reconciliation_tour_credit,
        name="billing_reconciliation_tour_credit",
    ),
    path(
        "admin/reconciliation/send-through-stripe/<int:member_pk>/",
        views.reconciliation_send_credits,
        name="billing_reconciliation_send_credits",
    ),
    path(
        "admin/reconciliation/snapshots/form/",
        views.reconciliation_snapshot_form,
        name="billing_reconciliation_snapshot_form",
    ),
    path(
        "admin/reconciliation/snapshots/take/",
        views.reconciliation_snapshot_take,
        name="billing_reconciliation_snapshot_take",
    ),
    path(
        "admin/reconciliation/snapshots/<int:pk>/",
        views.reconciliation_snapshot_detail,
        name="billing_reconciliation_snapshot_detail",
    ),
    path(
        "admin/reconciliation/snapshots/<int:pk>/delete/",
        views.reconciliation_snapshot_delete,
        name="billing_reconciliation_snapshot_delete",
    ),
    path(
        "admin/connect-platform/test/",
        views.billing_test_platform_connection,
        name="billing_test_platform_connection",
    ),
    path(
        "admin/connect-platform/save/",
        views.billing_save_connect_platform,
        name="billing_save_connect_platform",
    ),
    path(
        "admin/connect-platform/switch-account/",
        views.billing_switch_stripe_account,
        name="billing_switch_stripe_account",
    ),
]
