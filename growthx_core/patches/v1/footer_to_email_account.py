"""GrowthX's email footer line moves from System Settings to the default outgoing Email Account, so each
sending account carries its own line and a Team Back Office email doesn't carry GrowthX's. The work is
setup.install.move_footer_to_email_account(), which also runs after every migrate: it finishes there if this
site has no default outgoing account yet."""

from growthx_core.setup.install import move_footer_to_email_account


def execute():
	move_footer_to_email_account()
