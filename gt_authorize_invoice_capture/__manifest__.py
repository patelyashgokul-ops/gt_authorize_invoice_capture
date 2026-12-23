{
    'name': 'Authorize.Net Invoice Capture',
    'summary': 'Controlled Authorize.Net invoice payments, refunds and transaction recovery.',
    'version': '20.0.4.0.0',
    'author': 'Golok Technology',
    'category': 'Accounting/Accounting',
    'license': 'OPL-1',
    'price': 199.0,
    'currency': 'USD',
    'depends': ['account', 'payment', 'account_payment', 'payment_authorize', 'mail'],
    'data': ['security/groups.xml', 'security/ir.access.csv', 'views/registers.xml', 'views/native.xml', 'views/payment.xml', 'views/reversal.xml', 'views/settlement.xml'],
    'installable': True,
    'application': True,
}
