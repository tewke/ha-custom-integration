# Tewke Home Assistant Integration

![status_badge](https://img.shields.io/badge/status-beta-red)
[![Validate HACS](https://github.com/tewke/ha-custom-integration/actions/workflows/hacs.yml/badge.svg)](https://github.com/tewke/ha-custom-integration/actions/workflows/hacs.yml)
[![Validate hassfest](https://github.com/tewke/ha-custom-integration/actions/workflows/hassfest.yml/badge.svg)](https://github.com/tewke/ha-custom-integration/actions/workflows/hassfest.yml)

- [Tewke Home Assistant Integration](#tewke-home-assistant-integration)
  - [Features](#features)
  - [Prerequisites](#prerequisites)
  - [How to install](#how-to-install)
    - [Home Assistant Marketplace](#home-assistant-marketplace-recommended)
    - [Manual](#manual)
  - [Issues](#issues)

A Home Assistant integration for Tewke devices.

## Features

- [x] Scene control[^1]
  - [x] As lights
  - [x] As fans[^2]
  - [x] As switches
- [x] Target control (default disabled)
- [x] Climate control (bridge Home Assistant `climate` entities to the Tap Climate Control screen)
- [x] Sensor data
- [x] Repair flow for new Scenes
- [x] Reconfigure flow

[^1]: This only affects how the Scenes appear in Home Assistant. The Wall
Dock only supports resistive or near-resistive loads.

[^2]: **The Tewke Tap Wall Dock does not support inductive loads. Connecting
a fan or other inductive device will result in permanent damage to your
hardware.** This is strictly a convenience feature for separating a Scene
that controls something other than lights from the rest of the Scenes.

## Prerequisites

Before you can use this integration, enable local Home Assistant discovery on
each Tewke Tap in the Tewke mobile app:

1. For automatic discovery, make sure your Tewke Tap is connected to the same
   local network as your Home Assistant instance.
2. Open the **Tewke** mobile app and select the Tap you want to add.
3. Select the gear icon in the top right to open **Tap advanced settings**,
   then scroll to **Local integrations**.
4. Turn on **Home Assistant (BETA)**.

Once enabled, Home Assistant will automatically discover your Tap under
**Settings** > **Devices & services**.

If your Tap and Home Assistant are on separate routed VLANs or subnets without
mDNS forwarding, open **Settings** > **Devices & services** >
**Add integration**, search for **Tewke**, and select
**Enter IP address or hostname manually (advanced)**.

Home Assistant 2026.11 or newer includes the built-in **Marketplace**. On Home
Assistant 2026.10 and older, you will need [HACS](https://www.hacs.xyz/)
installed instead.

## How to install

There are multiple ways of installing the integration.

### Home Assistant Marketplace (Recommended)

1. In Home Assistant, go to **Settings** > **Marketplace** (if opening it for
   the first time, read and accept the community content warning).
2. Search for **Tewke**, open the integration page, and select **Install**,
   then confirm **Install** in the dialog.
3. If Home Assistant prompts for a restart under **Settings** > **System** >
   **Repairs**, restart Home Assistant so the integration can be loaded.

> On Home Assistant 2026.10 and older, open **HACS**, search for **Tewke**,
> select **Download**, and restart Home Assistant.

### Manual

You should use the [latest release on Github](https://github.com/tewke/ha-custom-integration/releases/latest).

To install, place the contents of `custom_components` into the
`<config directory>/custom_components` folder of your Home Assistant
installation. Once installed, remember to restart your Home Assistant
instance for the integration to be picked up.

## Issues

If you have found a bug or have a feature request, please [raise it](https://github.com/tewke/ha-custom-integration/issues).
