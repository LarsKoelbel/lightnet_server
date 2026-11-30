#!/bin/bash
sudo iptables -t nat -I POSTROUTING 1 -s $1 -o wlan0 -j RETURN
