app_name = "aftership_connector"
app_title = "AfterShip Connector"
app_publisher = "hussain@buildwithhussain.com"
app_description = "AfterShip shipping aggregator and tracking connector"
app_email = "hussain@buildwithhussain.com"
app_license = "mit"

# Fixtures
# --------
fixtures = [
	{
		"doctype": "Custom Field",
		"filters": {
			"name": [
				"in",
				[
					"Quotation-custom_delivery_option",
					"Quotation-custom_shipping_slug",
					"Quotation-custom_shipping_service_type",
					"Quotation-custom_shipping_shipper_account_id",
					"Sales Order-custom_delivery_option",
					"Sales Order-custom_shipping_slug",
					"Sales Order-custom_shipping_service_type",
					"Sales Order-custom_shipping_shipper_account_id",
					"Sales Order-custom_awb_number",
					"Sales Order-custom_label_url",
					"Sales Order-custom_delivery_time",
					"Sales Order-custom_return_status",
					"Sales Order Item-custom_awb_number",
					"Sales Order Item-custom_label_url",
					"Shipment-custom_aftership_section",
					"Shipment-custom_shipper_account_id",
					"Shipment-custom_slug",
					"Shipment-custom_service_type",
					"Shipment-custom_aftership_tracking_id",
					"Shipment-custom_rate_selected",
					"Shipment-custom_is_return",
					"Shipment-custom_label_url",
					"Shipment-custom_tag",
					"Shipment-custom_subtag",
					"Shipment-custom_cost_amount",
					"Shipment-custom_cost_currency",
				],
			]
		},
	}
]

# Apps
# ------------------

# required_apps = []

# Each item in the list will be shown as an app in the apps page
# add_to_apps_screen = [
# 	{
# 		"name": "aftership_connector",
# 		"logo": "/assets/aftership_connector/logo.png",
# 		"title": "AfterShip Connector",
# 		"route": "/aftership_connector",
# 		"has_permission": "aftership_connector.api.permission.has_app_permission"
# 	}
# ]

# Includes in <head>
# ------------------

# include js, css files in header of desk.html
# app_include_css = "/assets/aftership_connector/css/aftership_connector.css"
# app_include_js = "/assets/aftership_connector/js/aftership_connector.js"

# include js, css files in header of web template
# web_include_css = "/assets/aftership_connector/css/aftership_connector.css"
# web_include_js = "/assets/aftership_connector/js/aftership_connector.js"

# include custom scss in every website theme (without file extension ".scss")
# website_theme_scss = "aftership_connector/public/scss/website"

# include js, css files in header of web form
# webform_include_js = {"doctype": "public/js/doctype.js"}
# webform_include_css = {"doctype": "public/css/doctype.css"}

# include js in page
# page_js = {"page" : "public/js/file.js"}

# include js in doctype views
doctype_js = {
	"Delivery Note": "public/js/delivery_note.js",
	"Shipment": "public/js/shipment.js",
}
# doctype_js = {"doctype" : "public/js/doctype.js"}
# doctype_list_js = {"doctype" : "public/js/doctype_list.js"}
# doctype_tree_js = {"doctype" : "public/js/doctype_tree.js"}
# doctype_calendar_js = {"doctype" : "public/js/doctype_calendar.js"}

# Svg Icons
# ------------------
# include app icons in desk
# app_include_icons = "aftership_connector/public/icons.svg"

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
# 	"methods": "aftership_connector.utils.jinja_methods",
# 	"filters": "aftership_connector.utils.jinja_filters"
# }

# Installation
# ------------

# before_install = "aftership_connector.install.before_install"
# after_install = "aftership_connector.install.after_install"

# Uninstallation
# ------------

# before_uninstall = "aftership_connector.uninstall.before_uninstall"
# after_uninstall = "aftership_connector.uninstall.after_uninstall"

# Integration Setup
# ------------------
# To set up dependencies/integrations with other apps
# Name of the app being installed is passed as an argument

# before_app_install = "aftership_connector.utils.before_app_install"
# after_app_install = "aftership_connector.utils.after_app_install"

# Integration Cleanup
# -------------------
# To clean up dependencies/integrations with other apps
# Name of the app being uninstalled is passed as an argument

# before_app_uninstall = "aftership_connector.utils.before_app_uninstall"
# after_app_uninstall = "aftership_connector.utils.after_app_uninstall"

# Desk Notifications
# ------------------
# See ivendframework.core.notifications.get_notification_config

# notification_config = "aftership_connector.notifications.get_notification_config"

# Permissions
# -----------
# Permissions evaluated in scripted ways

# permission_query_conditions = {
# 	"Event": "ivendframework.desk.doctype.event.event.get_permission_query_conditions",
# }
#
# has_permission = {
# 	"Event": "ivendframework.desk.doctype.event.event.has_permission",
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

doc_events = {
	"Shipment": {
		"before_submit": "aftership_connector.shipment.before_submit",
		"on_submit": "aftership_connector.shipment.on_submit",
		"on_cancel": "aftership_connector.shipment.on_cancel",
	},
}

# Scheduled Tasks
# ---------------

# scheduler_events = {
# 	"all": [
# 		"aftership_connector.tasks.all"
# 	],
# 	"daily": [
# 		"aftership_connector.tasks.daily"
# 	],
# 	"hourly": [
# 		"aftership_connector.tasks.hourly"
# 	],
# 	"weekly": [
# 		"aftership_connector.tasks.weekly"
# 	],
# 	"monthly": [
# 		"aftership_connector.tasks.monthly"
# 	],
# }

# Testing
# -------

# before_tests = "aftership_connector.install.before_tests"

# Overriding Methods
# ------------------------------
#
# override_whitelisted_methods = {
# 	"ivendframework.desk.doctype.event.event.get_events": "aftership_connector.event.get_events"
# }
#
# each overriding function accepts a `data` argument;
# generated from the base implementation of the doctype dashboard,
# along with any modifications made in other Ivendframework apps
# override_doctype_dashboards = {
# 	"Task": "aftership_connector.task.get_dashboard_data"
# }

# exempt linked doctypes from being automatically cancelled
#
# auto_cancel_exempted_doctypes = ["Auto Repeat"]

# Ignore links to specified DocTypes when deleting documents
# -----------------------------------------------------------

# ignore_links_on_delete = ["Communication", "ToDo"]

# Request Events
# ----------------
# before_request = ["aftership_connector.utils.before_request"]
# after_request = ["aftership_connector.utils.after_request"]

# Job Events
# ----------
# before_job = ["aftership_connector.utils.before_job"]
# after_job = ["aftership_connector.utils.after_job"]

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
# 	"aftership_connector.auth.validate"
# ]

# Automatically update python controller files with type annotations for this app.
# export_python_type_annotations = True

# default_log_clearing_doctypes = {
# 	"Logging DocType Name": 30  # days to retain logs
# }
