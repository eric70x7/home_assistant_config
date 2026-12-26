#
# File: boost_controller.py
#
# Timed heat boost: force a zone to call for heat for N minutes regardless
# of temperature, then restore the original setpoint and HVAC mode.
#
# Solves the overshoot problem: the Trane's own (lagging) sensor keeps a
# call alive long after the rooms are warm. Ending the call on a timer,
# not the sensor, caps how much heat gets dumped into the zone.
#
# Interface:
#   call_service("app_daemon_boost/start_boost", zone="upstairs"|"downstairs"
#                [, minutes=<override>])
#
# Dashboard tiles use the virtual entities app.boost_upstairs /
# app.boost_downstairs (tap_action: call-service). The app emits two more
# virtual entities for the dashboards:
#   app.boost_<zone>_remaining  -- "idle" or "<m>m left"
#
# Persisted across AppDaemon restarts in the appdaemon/boost_state.json
# file (same directory convention as cooling_model_log.json), so a restart
# can never leave a zone stuck in boost.
#
# All setpoint/mode handling supports both plain setpoint (temperature)
# and range (target_temp_low/high) climates, mirroring set_temp.py.

import appdaemon.plugins.hass.hassapi as hass
import datetime
import json


DEFAULT_MINUTES = {"upstairs": 12, "downstairs": 18}


class BoostController(hass.Hass):

    def initialize(self):
        self.zones = {}

        for zone in ("upstairs", "downstairs"):
            # Config from apps.yaml (overridable per app instance), with
            # sensible defaults from today's measurements.
            climate = self.args.get(
                f"{zone}_climate",
                f"climate.{zone}_trane_thermostat")
            default_minutes = self.args.get(
                f"{zone}_minutes", DEFAULT_MINUTES[zone])
            # Optional: override sensor whose temperature we log per zone.
            monitor = self.args.get(f"{zone}_monitor")

            self.zones[zone] = {
                "climate": climate,
                "default_minutes": default_minutes,
                "monitor": monitor,
                "timer": None,       # appdaemon callback handle
                "tick_timer": None,  # per-minute countdown publisher
                "state": None,       # dict: original setpoint/mode + meta
            }

            # Restore any boost left running by a restart
            stashed = self._load_persisted(zone)
            if stashed:
                self.log(f"{zone}: restoring boost from persisted state")
                remaining = self._minutes_left(stashed)
                if remaining is not None and remaining > 0:
                    self._schedule_restore(zone, remaining * 60)
                else:
                    # Expired while AppDaemon was down: restore now
                    self._finish_boost(zone)
            else:
                # No active boost: make sure dashboards show idle
                self._publish_idle(zone)

        # Dashboard-facing app entity listening for tile taps
        self.listen_event(self._tile_event, "boost_controller_tap")
        self._publish_combined()

        # End a boost as soon as its thermostat stops calling for heat,
        # whatever caused it (threshold lowered, external automation, ...).
        # The per-minute countdown should never outlive the call it tracks.
        for zone, z in self.zones.items():
            self.listen_state(
                self._hvac_action_change,
                z["climate"], attribute="hvac_action",
                zone=zone)

        # Also expose cancel/extend as a proper HA service for scripts
        self.register_service(
            "boost_controller/start", self.start_boost)
        self.register_service(
            "boost_controller/cancel", self.cancel_boost)
        self.log("BoostController initialized: "
                 + ", ".join(f"{z}={v['default_minutes']}m"
                             for z, v in self.zones.items()))

    # ------------------------------------------------------------------
    # Service / tile entry points
    # ------------------------------------------------------------------

    def start_boost(self, zone=None, minutes=None, **kwargs):
        """Native service entry point: boost_controller/start."""
        if zone not in self.zones:
            self.log(f"start_boost: unknown zone {zone!r}", level="WARNING")
            return
        self._begin_boost(zone, minutes)

    def cancel_boost(self, zone=None, **kwargs):
        """Native service entry point: boost_controller/cancel."""
        if zone not in self.zones:
            self.log(f"cancel_boost: unknown zone {zone!r}", level="WARNING")
            return
        self._finish_boost(zone, cancelled=True)

    def _tile_event(self, event_name, data, kwargs):
        zone = data.get("zone")
        minutes = data.get("minutes")
        action = data.get("action", "toggle")
        if zone not in self.zones:
            self.log(f"tile event: unknown zone {zone!r}", level="WARNING")
            return
        if action == "cancel":
            self._finish_boost(zone, cancelled=True)
        elif action == "extend":
            self._begin_boost(zone, minutes, extend=True)
        elif action == "start":
            if self.zones[zone]["state"]:
                self._finish_boost(zone, cancelled=True)
            self._begin_boost(zone, minutes)
        else:  # toggle
            if self.zones[zone]["state"]:
                self._finish_boost(zone, cancelled=True)
            else:
                self._begin_boost(zone, minutes)

    # ------------------------------------------------------------------
    # Boost lifecycle
    # ------------------------------------------------------------------

    def _begin_boost(self, zone, minutes=None, extend=False):
        z = self.zones[zone]
        climate = z["climate"]

        # Minutes: explicit arg > extend remainder > zone default
        if not minutes:
            if extend and z["state"]:
                minutes = max(1, round(self._seconds_left(zone) / 60))
            else:
                minutes = z["default_minutes"]
        minutes = int(max(1, min(int(minutes or 0), 120)))

        # Snapshot originals only on a fresh boost
        if not extend or not z["state"]:
            mode = self.get_state(climate, attribute="hvac_mode")
            if mode in (None, "unknown", "unavailable"):
                mode = "heat"
            temp = self.get_state(climate, attribute="temperature")
            temp_low = self.get_state(climate, attribute="target_temp_low")
            temp_high = self.get_state(climate, attribute="target_temp_high")
            z["state"] = {
                "hvac_mode": mode,
                "temperature": temp,
                "target_temp_low": temp_low,
                "target_temp_high": temp_high,
                "started": datetime.datetime.now().isoformat(),
                "expires": (datetime.datetime.now()
                            + datetime.timedelta(minutes=minutes)).isoformat(),
                "start_monitor_temp": (self.get_state(z["monitor"])
                                       if z["monitor"] else None),
            }

        # Force the call: heat mode + high setpoint
        try:
            self.call_service(
                "climate/set_temperature", entity_id=climate,
                temperature=80, hvac_mode="heat")
        except Exception as e:
            self.log(f"{zone}: set_temperature failed: {e}", level="WARNING")
            # Fall back to mode-only call
            self.call_service("climate/set_hvac_mode",
                              entity_id=climate, hvac_mode="heat")

        # Fresh timer for every begin/extend
        if z["timer"]:
            try:
                if self.timer_running(z["timer"]):
                    self.cancel_timer(z["timer"])
            except Exception:
                pass
        z["timer"] = self.run_in(
            lambda kw: self._finish_boost(zone), minutes * 60)
        if z["tick_timer"]:
            self.cancel_timer(z["tick_timer"])
        self._publish_running(zone, minutes)
        z["tick_timer"] = self.run_every(
            lambda kw: self._tick(zone), self.datetime(), 1)

        self._persist(zone)
        self._publish_combined()
        self.log(f"{zone}: boost started for {minutes} min "
                 f"(was setpoint={z['state']['temperature']}, "
                 f"mode={z['state']['hvac_mode']})")

    def _publish_combined(self):
        """Single display entity: longest-running active zone countdown."""
        active_secs = [self._seconds_left(z) for z in self.zones
                       if self.zones[z]["state"]]
        if not active_secs:
            self.set_state("app.boost_remaining", state="idle",
                           attributes={"active": False})
            return
        secs = int(max(active_secs))
        self.set_state(
            "app.boost_remaining",
            state=f"{secs // 60}:{secs % 60:02d}",
            attributes={"active": True,
                        "seconds_left": secs,
                        "unit_of_measurement": None})

    def _hvac_action_change(self, entity, attribute, old, new, kwargs):
        """End the boost if the thermostat stops actively heating."""
        zone = kwargs["zone"]
        if new in ("idle", "off", "cooling", None, "unknown", "unavailable"):
            z = self.zones[zone]
            if z["state"]:
                self.log(f"{zone}: hvac_action {old} -> {new}; "
                         "ending boost early")
                self._finish_boost(zone)

    def _tick(self, zone):
        """Per-second countdown publisher for the dashboard display."""
        secs = int(self._seconds_left(zone))
        if secs <= 0:
            self._publish_idle(zone)
            return
        self.set_state(
            f"app.boost_{zone}_remaining",
            state=f"{secs // 60}:{secs % 60:02d}",
            attributes={"active": True,
                        "seconds_left": secs,
                        "expires": self.zones[zone]["state"].get("expires")})
        self._publish_combined()

    def _finish_boost(self, zone, cancelled=False):
        z = self.zones[zone]
        state = z["state"]
        if not state:
            self._publish_idle(zone)
            return

        for key in ("timer", "tick_timer"):
            if z[key]:
                try:
                    if self.timer_running(z[key]):
                        self.cancel_timer(z[key])
                except Exception:
                    pass
                z[key] = None

        climate = z["climate"]
        mode = state["hvac_mode"]
        try:
            if state["target_temp_low"] and state["target_temp_high"]:
                self.call_service(
                    "climate/set_temperature", entity_id=climate,
                    target_temp_low=float(state["target_temp_low"]),
                    target_temp_high=float(state["target_temp_high"]))
            elif state["temperature"] is not None:
                self.call_service(
                    "climate/set_temperature", entity_id=climate,
                    temperature=float(state["temperature"]))
            # If mode was not heat originally, put it back
            if mode and mode != "heat":
                self.call_service("climate/set_hvac_mode",
                                  entity_id=climate, hvac_mode=mode)
        except Exception as e:
            self.log(f"{zone}: restore failed: {e}", level="ERROR")
            # Last-resort safety: leave heat mode but drop setpoint low
            self.call_service("climate/set_temperature",
                              entity_id=climate, temperature=60)

        end_temp = self.get_state(z["monitor"]) if z["monitor"] else None
        started = state.get("started")
        started_t = (datetime.datetime.fromisoformat(started)
                     if started else None)
        runtime = ((datetime.datetime.now() - started_t).total_seconds() / 60
                   if started_t else None)
        self.log(f"{zone}: boost {'cancelled' if cancelled else 'finished'}"
                 + (f" after {runtime:.0f} min" if runtime else "")
                 + (f", monitor {state.get('start_monitor_temp')} -> {end_temp}"
                    if end_temp else ""))

        z["state"] = None
        self._clear_persisted(zone)
        self._publish_idle(zone)
        self._publish_combined()

    def _schedule_restore(self, zone, seconds):
        z = self.zones[zone]
        if z["timer"]:
            try:
                if self.timer_running(z["timer"]):
                    self.cancel_timer(z["timer"])
            except Exception:
                pass
        z["timer"] = self.run_in(lambda kw: self._finish_boost(zone), seconds)

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def _persist(self, zone):
        z = self.zones[zone]
        try:
            data = {}
            try:
                with open(self._path, "r") as f:
                    data = json.load(f)
            except (OSError, ValueError):
                pass
            data[zone] = z["state"]
            with open(self._path, "w") as f:
                json.dump(data, f)
        except OSError as e:
            self.log(f"persist failed: {e}", level="WARNING")

    def _clear_persisted(self, zone):
        try:
            with open(self._path, "r") as f:
                data = json.load(f)
            data.pop(zone, None)
            with open(self._path, "w") as f:
                json.dump(data, f)
        except (OSError, ValueError):
            pass

    def _load_persisted(self, zone):
        try:
            with open(self._path, "r") as f:
                data = json.load(f)
            return data.get(zone)
        except (OSError, ValueError):
            return None

    @property
    def _path(self):
        # Same directory convention as cooling_logger.py
        return "/homeassistant/appdaemon/boost_state.json"

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _seconds_left(self, zone):
        st = self.zones[zone]["state"]
        if not st:
            return 0
        exp = datetime.datetime.fromisoformat(st["expires"])
        return max(0, (exp - datetime.datetime.now()).total_seconds())

    def _minutes_left(self, st):
        if not st or not st.get("expires"):
            return None
        exp = datetime.datetime.fromisoformat(st["expires"])
        secs = (exp - datetime.datetime.now()).total_seconds()
        return max(0, int(secs / 60))

    # ------------------------------------------------------------------
    # Dashboard entities (virtual, HA state only)
    # ------------------------------------------------------------------

    def _publish_idle(self, zone):
        self.set_state(f"app.boost_{zone}", state="idle",
                       attributes={"active": False})
        self.set_state(f"app.boost_{zone}_remaining", state="idle",
                       attributes={"active": False})

    def _publish_running(self, zone, minutes):
        st = self.zones[zone]["state"]
        self.set_state(f"app.boost_{zone}", state=f"active {minutes} min",
                       attributes={"active": True,
                                   "duration": minutes,
                                   "expires": st.get("expires")})
        self.set_state(f"app.boost_{zone}_remaining", state=f"{minutes}m left",
                       attributes={"active": True, "duration": minutes})
