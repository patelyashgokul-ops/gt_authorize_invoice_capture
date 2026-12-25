{
    'name': 'Authorize.Net Capture',
    'support': 'patelyash.gokul@gmail.com',
    'live_test_url': 'https://mail.google.com/mail/?view=cm&fs=1&to=patelyash.gokul%40gmail.com&su=Schedule%20Demo%20-%20Authorize.Net%20Capture',
    'images': ['static/description/Golok-Authorize.Net-Capture.gif'],
    'description': 'Authorize.Net Invoice Capture requires an external merchant account. '
                   'Enabling backend operations permits sending merchant authentication, payment '
                   'profile IDs, USD amounts, transaction references and reporting queries to Authorize.Net.',
    'summary': 'Controlled Authorize.Net invoice payments, refunds and transaction recovery.',
    'version': '20.0.6.1.0',
    'author': 'Golok Technology',
    'category': 'Accounting/Accounting',
    'license': 'OPL-1',
    'price': 199.0,
    'currency': 'USD',
    'depends': ['account', 'payment', 'account_payment', 'payment_authorize', 'mail'],
    'data': ['security/groups.xml', 'security/ir.access.csv', 'views/registers.xml', 'views/native.xml', 'views/payment.xml', 'views/reversal.xml', 'views/settlement.xml',
             'views/dashboard.xml'],
    'assets': {'web.assets_backend': ['gt_authorize_invoice_capture/static/src/operations.*']},
    'installable': True,
    'application': True,
}
