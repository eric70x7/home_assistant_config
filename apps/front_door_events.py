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
import hashlib
import re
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
        self.camera_user = self.args.get("camera_user", "admin")
        self.camera_password = self.args.get("camera_password", "")
        self.camera_snapshot_url = self.args.get(
            "camera_snapshot_url", "http://192.168.0.22/cgi-bin/snapshot.cgi"
        )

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
        """Fetch a snapshot straight from the camera and write it locally.

        camera.snapshot was unreliable for this setup (the service call
        succeeded in HA but no file appeared), so we pull the JPEG from
        the camera's own snapshot.cgi over digest auth -- proven to work
        on this AD110 firmware -- and write the bytes ourselves.
        """
        ts = self.datetime().strftime("%Y%m%d_%H%M%S")
        name = f"person_{ts}.jpg"
        path = f"{self.media_dir}/{name}"
        data = self._camera_get(self.camera_snapshot_url)
        if not data or not data.startswith(b"\xff\xd8"):
            self.log(
                f"Camera snapshot fetch failed ({len(data or b'')} bytes)",
                level="WARNING",
            )
            return None
        try:
            with open(path, "wb") as f:
                f.write(data)
            self.log(f"Snapshot saved to {path} ({len(data)} bytes)")
            return name
        except OSError as e:
            self.log(f"Cannot write {path}: {e}", level="WARNING")
            return None

    def _camera_get(self, url):
        """GET a URL from the camera with digest auth; returns raw bytes."""
        # First request without auth to collect the digest challenge.
        try:
            resp = urllib.request.urlopen(url, timeout=10)
            return resp.read()
        except urllib.error.HTTPError as e:
            if e.code != 401:
                self.log(f"Camera GET {e.code}", level="WARNING")
                return None
            auth = e.headers.get("WWW-Authenticate", "")
        except Exception as e:  # noqa: BLE001
            self.log(f"Camera GET failed: {e}", level="WARNING")
            return None

        def grab(key):
            m = re.search(key + '=([^,"\s]+)', auth)
            return m.group(1) if m else ""

        realm, nonce, opaque = grab("realm"), grab("nonce"), grab("opaque")
        if not nonce:
            self.log("Camera digest challenge unparsable", level="WARNING")
            return None
        path = "/" + url.split("/", 3)[-1] if url.count("/") > 2 else "/"
        ha1 = hashlib.md5(
            f"{self.camera_user}:{realm}:{self.camera_password}".encode()
        ).hexdigest()
        ha2 = hashlib.md5(f"GET:{path}".encode()).hexdigest()
        cnonce = "frontdoor"
        response = hashlib.md5(
            f"{ha1}:{nonce}:00000001:{cnonce}:auth:{ha2}".encode()
        ).hexdigest()
        value = (
            f'Digest username="{self.camera_user}", realm="{realm}", '
            f'nonce="{nonce}", uri="{path}", cnonce="{cnonce}", nc=00000001, '
            f'qop=auth, response="{response}"'
        )
        if opaque:
            value += f', opaque="{opaque}"'
        req = urllib.request.Request(url, headers={"Authorization": value})
        try:
            resp = urllib.request.urlopen(req, timeout=10)
            return resp.read()
        except Exception as e:  # noqa: BLE001
            self.log(f"Camera GET (auth) failed: {e}", level="WARNING")
            return None

    # ------------------------------------------------------------------
    # Notification

    def _notify(self, snapshot_name):
        msg = "Person at the front door."
        data = {}
        if snapshot_name:
            # URL path of the saved file, served by HA's web server
            # (config/www maps to /local/...). HTTPS-padlock-friendly.
            data = {"image": f"/local/front_door/human/{snapshot_name}"}
        try:
            # AppDaemon wants "domain/service" (slash), not HA's dot form.
            domain, service = self.notify_target.split(".", 1)
            self.call_service(
                f"{domain}/{service}", title="Front door", message=msg, data=data
            )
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
