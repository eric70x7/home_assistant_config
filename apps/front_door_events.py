"""Front-door human alerts.

When the doorbell's PIR motion alarm fires (the AD110's practical
person-presence signal; its SMD/human entities never fire on this firmware):

  - saves a timestamped snapshot of the camera to
    /config/www/front_door/human/person_<timestamp>.jpg
    (browsable in the HA media browser and via the config file share),
  - notifies the configured phone with that image attached,
  - turns on the front lights for a configurable interval (restoring the
    prior state afterwards, so the sunset schedule is not cut short).

Clips and snapshots themselves stay on the doorbell's SD card, which loops;
nothing is fetched over the CGI download endpoints, which are known to hang
this doorbell family (AD110).
"""
import os
import time
import urllib.error
import urllib.request

import appdaemon.plugins.hass.hassapi as hass


class FrontDoorEvents(hass.Hass):
    def initialize(self):
        self.human_sensor = self.args.get(
            "human_sensor", "binary_sensor.front_door_alarm_local"
        )
        self.snapshot_entity = self.args.get(
            "snapshot_entity", "camera.front_door_main"
        )
        self.notify_target = self.args.get(
            "notify_target", "notify.mobile_app_jonesey"
        )
        self.media_dir = self.args.get(
            "media_dir", "/config/www/front_door/human"
        )
        self.light_entity = self.args.get("light_entity", "switch.front_lights")
        self.light_seconds = int(self.args.get("light_on_seconds", 300))
        # Base URL that can serve /local/... files to the phone (needed
        # for notification images; relative paths are unreliable in push).
        self.external_url = self.args.get("external_url", "").rstrip("/")

        self._light_timer = None
        self._lights_were_on = None

        self.listen_state(self._on_human, self.human_sensor, new="on")

        self.log(
            f"FrontDoorEvents ready (human={self.human_sensor}, "
            f"light={self.light_entity} for {self.light_seconds}s)"
        )

    # ------------------------------------------------------------------
    # Human detected

    def _on_human(self, entity, attribute, old, new, kwargs):
        # The camera takes its snapshot a second or two behind the sensor
        # flip; a short delay keeps the frame from being a closing door.
        self.run_in(self._handle_human, 3)

    def _handle_human(self, kwargs):
        snapshot = self._save_snapshot()
        self._notify(snapshot)
        self._lights_on()

    # ------------------------------------------------------------------
    # Snapshot

    def _save_snapshot(self):
        """Fetch the camera image via HA's REST API and write it locally.

        camera.snapshot service calls reported success but the file never
        appeared (verified for both AppDaemon-invoked and one interactive
        call with the same entity). Fetching /api/camera_proxy/<entity>
        as bytes with the Supervisor token and writing the file ourselves
        removes the unobservable step.
        """
        ts = self.datetime().strftime("%Y%m%d_%H%M%S")
        name = f"person_{ts}.jpg"
        path = f"{self.media_dir}/{name}"
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            self.log("SUPERVISOR_TOKEN not set; cannot fetch snapshot",
                     level="WARNING")
            return None
        url = (
            f"http://supervisor/core/api/camera_proxy/{self.snapshot_entity}"
            f"?time={ts}"
        )
        data = None
        # camera_proxy can 500 while the stream wakes up; retry briefly.
        for attempt in range(3):
            req = urllib.request.Request(
                url, headers={"Authorization": f"Bearer {token}"}
            )
            try:
                resp = urllib.request.urlopen(req, timeout=15)
                data = resp.read()
                if data and data.startswith(b"\xff\xd8"):
                    break
                self.log(
                    f"camera_proxy attempt {attempt + 1}: non-JPEG "
                    f"({len(data)} bytes)",
                    level="WARNING",
                )
            except urllib.error.HTTPError as e:
                body = b""
                try:
                    body = e.read()[:200]
                except Exception:  # noqa: BLE001
                    pass
                self.log(
                    f"camera_proxy attempt {attempt + 1}: HTTP {e.code} "
                    f"{body.decode(errors='replace')}",
                    level="WARNING",
                )
            except Exception as e:  # noqa: BLE001
                self.log(
                    f"camera_proxy attempt {attempt + 1}: {e}",
                    level="WARNING",
                )
            data = None
            if attempt < 2:
                time.sleep(3)
        if not data:
            return None
        try:
            with open(path, "wb") as f:
                f.write(data)
            self.log(f"Snapshot saved to {path} ({len(data)} bytes)")
            return name
        except OSError as e:
            self.log(f"Cannot write {path}: {e}", level="WARNING")
            return None

    # ------------------------------------------------------------------
    # Notification

    def _notify(self, snapshot_name):
        msg = "Person at the front door."
        data = {}
        if snapshot_name and self.external_url:
            data = {
                "image": (
                    f"{self.external_url}/local/front_door/human/"
                    f"{snapshot_name}"
                )
            }
        try:
            # AppDaemon wants "domain/service" (slash), not HA's dot form.
            domain, service = self.notify_target.split(".", 1)
            self.call_service(
                f"{domain}/{service}", title="Front door", message=msg, data=data
            )
            self.log(f"Notified via {self.notify_target} (data={data})")
        except Exception as e:  # noqa: BLE001
            self.log(f"Notify failed: {e}", level="WARNING")

    # ------------------------------------------------------------------
    # Lights

    def _lights_on(self):
        if self._light_timer:
            return  # already in a pending on-cycle
        domain = self.light_entity.split(".")[0]
        try:
            was_on = self.get_state(self.light_entity) == "on"
        except Exception:  # noqa: BLE001
            was_on = False
        if was_on:
            return  # schedule owns the light; leave it alone
        self._lights_were_on = was_on
        self.call_service(f"{domain}/turn_on", entity_id=self.light_entity)
        self._light_timer = self.run_in(self._lights_off, self.light_seconds)
        self.log(f"Front lights on for {self.light_seconds}s")

    def _lights_off(self, kwargs):
        self._light_timer = None
        if self._lights_were_on:
            return  # should not happen (guarded at turn-on), but stay safe
        domain = self.light_entity.split(".")[0]
        self.call_service(f"{domain}/turn_off", entity_id=self.light_entity)
        self.log("Front lights off")
