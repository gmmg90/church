#!/bin/sh
# Reinizializza il pannello LCD ILI9806G (senza questo resta nero)
echo 0 > /sys/devices/platform/rda-fb/enabled
echo 0 > /sys/devices/platform/rda-gouda/enabled
sleep 1
echo 1 > /sys/devices/platform/rda-gouda/enabled
echo 1 > /sys/devices/platform/rda-fb/enabled
echo 255 > /sys/class/backlight/rda-backlight/brightness
