# Fires a custom HA event for boost_controller.py (AppDaemon) to handle.
# Used by the dashboard tile's hold_action to cancel a boost early.
zone = data.get("zone", "upstairs")
if zone not in ("upstairs", "downstairs"):
    zone = "upstairs"
hass.bus.fire("boost_controller_tap", {"zone": zone, "action": "cancel"})
