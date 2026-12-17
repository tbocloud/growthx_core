app_name = "growthx_core"
app_title = "GrowthX Core"
app_publisher = "TBO GrowthX"
app_description = "GrowthX API: billing, partners, subscriptions and tenant provisioning"
app_email = "support@teambackoffice.com"
app_license = "mit"

# Apps
# ------------------

required_apps = ["erpnext"]

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "growthx_core",
# 		"logo": "/assets/growthx_core/logo.png",
# 		"title": "GrowthX Core",
# 		"route": "/growthx_core",
# 		"has_permission": "growthx_core.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/growthx_core/css/growthx_core.css"
# app_include_js = "/assets/growthx_core/js/growthx_core.js"

# include js, css files in header of web template
# web_include_css = "/assets/growthx_core/css/growthx_core.css"
# web_include_js = "/assets/growthx_core/js/growthx_core.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "growthx_core/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "growthx_core/public/icons.svg"

# Home Pages
# ----------

# application home page (will override Website Settings)
# home_page = "login"

# website user home page (by Role)
# role_home_page = {
# 	"Role": "home_page"
# }

# Generators
# ----------

# automatically create page for each record of this doctype
# website_generators = ["Web Page"]

# Jinja
# ----------

# add methods and filters to jinja environment
# jinja = {
# 	"methods": "growthx_core.utils.jinja_methods",
# 	"filters": "growthx_core.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "growthx_core.install.before_install"
# after_install = "growthx_core.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "growthx_core.uninstall.before_uninstall"
# after_uninstall = "growthx_core.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "growthx_core.utils.before_app_install"
# after_app_install = "growthx_core.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "growthx_core.utils.before_app_uninstall"
# after_app_uninstall = "growthx_core.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See frappe.core.notifications.get_notification_config

# notification_config = "growthx_core.notifications.get_notification_config"

# Awesome Bar
# -----------
# Extra search results: list of dicts with label, description, route, index.
# route: ["List", "ToDo"], "/desk/docs/some/page", or "https://example.com"
# awesomebar_search = ["growthx_core.search.awesomebar_results"]

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "frappe.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "frappe.desk.doctype.event.event.has_permission",
# }

# DocType Class
# ---------------
# Override standard doctype classes

# override_doctype_class = {
# 	"ToDo": "custom_app.overrides.CustomToDo"
# }

# Document Events
# ---------------
# Hook on document methods and events

# doc_events = {
# 	"*": {
# 		"on_update": "method",
# 		"on_cancel": "method",
# 		"on_trash": "method"
# 	}
# }

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"growthx_core.tasks.all"
# 	],
# 	"daily": [
# 		"growthx_core.tasks.daily"
# 	],
# 	"hourly": [
# 		"growthx_core.tasks.hourly"
# 	],
# 	"weekly": [
# 		"growthx_core.tasks.weekly"
# 	],
# 	"monthly": [
# 		"growthx_core.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "growthx_core.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"frappe.desk.doctype.event.event.get_events": "growthx_core.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Frappe apps
# override_doctype_dashboards = {
# 	"Task": "growthx_core.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["growthx_core.utils.before_request"]
# after_request = ["growthx_core.utils.after_request"]

# Job Events
# ----------
# before_job = ["growthx_core.utils.before_job"]
# after_job = ["growthx_core.utils.after_job"]

# User Data Protection
# --------------------

# user_data_fields = [
# 	{
# 		"doctype": "{doctype_1}",
# 		"filter_by": "{filter_by}",
# 		"redact_fields": ["{field_1}", "{field_2}"],
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_2}",
# 		"filter_by": "{filter_by}",
# 		"partial": 1,
# 	},
# 	{
# 		"doctype": "{doctype_3}",
# 		"strict": False,
# 	},
# 	{
# 		"doctype": "{doctype_4}"
# 	}
# ]

# Authentication and authorization
# --------------------------------

# auth_hooks = [
# 	"growthx_core.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }

# Translation
# ------------
# List of apps whose translatable strings should be excluded from this app's translations.
# ignore_translatable_strings_from = []


# GrowthX
# -------

fixtures = [
	{
		"dt": "Role",
		"filters": [
			[
				"name",
				"in",
				[
					"GrowthX Customer",
					"GrowthX Partner",
					"GrowthX Admin",
					"GrowthX Content Editor",
					"GrowthX Site Sync",
				],
			]
		],
	},
]

# Bearer tokens issued by `auth.login` / `auth.signup` (see growthx_core/tokens.py); then nothing else signs a
# content-editor-only account in: an old desk cookie, an API key, an OAuth token (growthx_core.desk_access)
auth_hooks = ["growthx_core.tokens.authenticate_request", "growthx_core.desk_access.refuse_frappe_access"]

# Desk's "Reset OTP Secret" is for System Managers only: Frappe lets a user reset their own, and a
# password-reset link signs in without two-factor (growthx_core.login_code.reset_otp_secret).
# Frappe's set-password page refuses a content editor's reset key, and its sign-in link goes only to the
# account's own address (growthx_core.desk_access).
override_whitelisted_methods = {
	"frappe.twofactor.reset_otp_secret": "growthx_core.login_code.reset_otp_secret",
	"frappe.core.doctype.user.user.update_password": "growthx_core.desk_access.update_password",
	"frappe.www.login.send_login_link": "growthx_core.desk_access.send_login_link",
}

# Content-editor-only accounts never get a Frappe session (growthx_core.desk_access): desk sign-in
# answers them as a wrong password, before the password; every other sign-in is refused.
before_login = ["growthx_core.desk_access.before_login"]
on_login = ["growthx_core.desk_access.on_login"]
on_session_creation = ["growthx_core.desk_access.on_session_creation"]

# Every /api/method/growthx_core.api.v1.* response uses the contract's JSON and error shape,
# including errors that Frappe raises before our code runs (e.g. an expired token).
after_request = ["growthx_core.api.v1._core.after_request"]

# /pay_for_site?site=<host>: the Pay now target on Press's suspended page (growthx_core.billing.pay_for_site)
page_renderer = ["growthx_core.billing.pay_for_site.PayForSitePage"]

# Site settings Core needs (email footer); see setup/install.py
after_install = "growthx_core.setup.install.after_install"
after_migrate = ["growthx_core.setup.install.after_migrate"]

# Online checkout (PayU): a payment that settles a GX Checkout's invoice activates its plan.
# GST invoice numbers GX/26-27/0001 (growthx_core.setup.gst): the financial year from its dates. A brand's
# own series (GX Brand invoice_series, e.g. TBO/.GXFY./.####) uses it too.
naming_series_variables = {"GXFY": "growthx_core.setup.gst.naming_fiscal_year"}

# The Team Back Office Tax Invoice prints its logo from the page itself (growthx_core.billing.tax_invoice).
jinja = {"methods": ["growthx_core.billing.tax_invoice.tbo_invoice_logo"]}

doc_events = {
	"Payment Entry": {
		"on_submit": "growthx_core.billing.payu.on_payment_entry_submit",
		"on_cancel": "growthx_core.billing.payu.on_payment_entry_cancel",
	},
}

# frappe_payu's payment receipt: Core's email layout, in the brand the paid invoice was issued under
# (growthx_core.billing.payu_brand).
payu_confirmation_overrides = ["growthx_core.billing.payu_brand.confirmation_overrides"]

scheduler_events = {
	"cron": {
		# Resume provisioning jobs that are waiting on Press, or whose worker died;
		# refresh a product website's blog when a scheduled post has gone live
		"* * * * *": [
			"growthx_core.provisioning.runner.resume_pending",
			"growthx_core.website_refresh.refresh_newly_live_posts",
		],
		# "Talk to an expert" reminders, 24 h and 1 h before each call
		"*/5 * * * *": ["growthx_core.api.v1.appointments.send_reminders"],
		# Custom domains waiting on the customer's DNS record or on Press's HTTPS certificate
		"*/10 * * * *": ["growthx_core.provisioning.custom_domains.check_pending"],
	},
	# Renewals: reminders, grace, suspension and archiving (does nothing until GX Billing Settings is enabled);
	# tboindia Sales Orders still to send (does nothing while tboindia_sales_orders is off)
	"hourly": [
		"growthx_core.billing.renewals.run",
		"growthx_core.billing.tboindia.sync.retry_pending",
	],
	"daily": [
		"growthx_core.tokens.delete_expired_tokens",
		"growthx_core.partners.notifications.send_trial_reminders",
	],
}
