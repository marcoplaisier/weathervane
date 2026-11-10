Weathervane for the Raspberry Pi
================================

Requirements
-----------
* httpx
* spidev
* gpiozero


Installation
------------
1. Update and upgrade the Raspberry Pi

   ::

      sudo curl https://raw.githubusercontent.com/marcoplaisier/weathervane/master/install.sh | sudo bash

Running
-------
1. The application is installed as a systemd service. It automatically starts up after boot

WiFi Watchdog
-------------
The installation includes a WiFi watchdog service that monitors network connectivity and automatically reboots the Raspberry Pi if WiFi connection is lost. This is particularly useful for older Raspberry Pi models that may have difficulty maintaining stable WiFi connections.

**Configuration:**

* Check interval: 60 seconds
* Failure threshold: 3 consecutive failures before reboot
* The watchdog pings the default gateway or falls back to 8.8.8.8

**Management:**

* Check status: ``sudo systemctl status wifi-watchdog.service``
* View logs: ``sudo journalctl -u wifi-watchdog.service -f``
* Disable: ``sudo systemctl disable --now wifi-watchdog.service``
* Enable: ``sudo systemctl enable --now wifi-watchdog.service``

Home Assistant
--------------
Weathervane can send its weather data to Home Assistant over MQTT. The device and its sensors are registered through MQTT discovery. This is optional and has its own configuration file. If the file is missing, or Home Assistant or the broker is unavailable, the display keeps working as usual and the weather data for Home Assistant is dropped.

**Setup:**

1. Set up the MQTT integration in Home Assistant, with a broker that the Raspberry Pi can reach
2. Copy ``homeassistant.ini.example`` to ``homeassistant.ini`` in the installation folder and fill in the broker details
3. Make the file readable for the service only: ``sudo chown weathervane:weathervane homeassistant.ini && sudo chmod 600 homeassistant.ini``
4. Restart the service: ``sudo systemctl restart weathervane.service``

The sensors show as unavailable while the weather data has an error, instead of showing placeholder values. The "Weather data error" sensor shows the error itself.

Testing
-------
Run the tests in the folder tests.

Hardware
--------
This program does nothing really interesting on its own. It will be connected to a real weathervane that continuously displays the wind direct, wind speed and air pressure.

Encryption of promtail config
--------
openssl enc -pbkdf2 -aes-256-cbc -salt -in promtail-config-decrypted.yaml -out promtail-config-encrypted.yaml -k "<password>"
