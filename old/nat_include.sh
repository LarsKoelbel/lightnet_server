#!/bin/bash
sudo iptables -t nat -D POSTROUTING -s $1 -o wlan0 -j RETURN

