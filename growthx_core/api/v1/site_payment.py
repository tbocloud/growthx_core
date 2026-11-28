"""The suspended-site Pay now target under the API:

    GET /api/method/growthx_core.api.v1.site_payment.go?site=<host the visitor used>

The same answers as the page /pay_for_site (growthx_core.billing.pay_for_site), which is what Press's suspended
page links to: a site GrowthX bills goes to sign-in and then the Billing page, anything else gets the neutral page.
Public, read-only, 30 requests a minute per IP address, counted together with the page.
"""

from growthx_core.api.v1._core import endpoint, query
from growthx_core.billing import pay_for_site


@endpoint(methods=("GET",), auth=False)
def go():
	pay_for_site.check_rate_limit()  # the page's count: 30 a minute per IP address for both together
	return pay_for_site.response(query().get("site"))
