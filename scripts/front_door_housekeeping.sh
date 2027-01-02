#!/usr/bin/env bash
# Delete human-event snapshots older than 90 days (2159 hours + slack).
find /homeassistant/www/front_door/human -maxdepth 1 -type f -name 'person_*.jpg' \
  -mmin +131000 -delete
