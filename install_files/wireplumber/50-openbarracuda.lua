-- Razer Barracuda 2.4 dongle — fix device metadata
--
-- Fixes:
--   1. Terminal type 0x0301 (Speaker) → headset icon and form factor
--   2. Hide bogus S/PDIF (IEC958) profiles from the USB descriptor
--
-- WirePlumber 0.4 (legacy)
-- Install to: ~/.config/wireplumber/main.lua.d/50-openbarracuda.lua

rule = {
  matches = {
    {
      { "device.vendor.id", "equals", "0x1532" },
      { "device.product.id", "equals", "0x0584" },
    },
    {
      { "device.vendor.id", "equals", "0x1532" },
      { "device.product.id", "equals", "0x0550" },
    },
  },
  apply_properties = {
    ["device.form-factor"] = "headset",
    ["device.icon-name"] = "audio-headset-analog-usb",
    ["api.alsa.use-acp"] = true,
    ["device.profile-set"] = "razer-barracuda.conf",
  },
}

table.insert(alsa_monitor.rules, rule)
