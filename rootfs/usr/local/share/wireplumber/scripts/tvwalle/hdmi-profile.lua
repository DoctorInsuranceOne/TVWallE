-- TVWallE: use the screen's sound setting on a card that has one.
--
-- On most newer PCs one sound card carries both the display outputs (HDMI /
-- DisplayPort) and the PC's own jacks, and it runs in one setting (profile) at
-- a time: "HDMI out + mic in", "line out + mic in", ... WirePlumber picks the
-- available profile with the highest priority, and analog ranks above HDMI
-- (6565 against 5965). A jack the board can't sense counts as available, so
-- the card ends up on analog, TVWallE's rules switch that output off, and the
-- TV is silent (measured on the Beelink Mini S12 Pro, 2026-11-30).
--
-- This hook runs before WirePlumber's own profile choice: on any ALSA card
-- with an HDMI/DisplayPort profile whose screen is plugged in (available
-- "yes"), it takes the highest-priority such profile. With no screen plugged
-- in it chooses nothing and WirePlumber decides as before. It runs again
-- whenever a card's profiles change (a screen switched on or off).
--
-- Installed by TVWallE provision/install.sh; loaded through
-- /etc/wireplumber/wireplumber.conf.d/50-tvwalle.conf. Check with:
-- sudo tvwalle-sound

cutils = require ("common-utils")
log = Log.open_topic ("s-device")

-- tvwalle-pick-begin (tested on its own; keep it free of WirePlumber calls)
local function tvwalle_pick_hdmi (profiles)
  local best = nil
  for _, p in ipairs (profiles) do
    if type (p.name) == "string" and p.name:find ("hdmi", 1, true)
        and p.available == "yes"
        and (best == nil or (p.priority or 0) > (best.priority or 0)) then
      best = p
    end
  end
  return best
end
-- tvwalle-pick-end

SimpleEventHook {
  name = "device/tvwalle-hdmi-profile",
  before = {
    "device/find-stored-profile",
    "device/find-preferred-profile",
    "device/find-best-profile",
    "device/apply-profile",
  },
  interests = {
    EventInterest {
      Constraint { "event.type", "=", "select-profile" },
    },
  },
  execute = function (event)
    if event:get_data ("selected-profile") then
      return
    end
    local device = event:get_subject ()
    if device.properties ["device.api"] ~= "alsa" then
      return
    end
    local profiles = {}
    for p in device:iterate_params ("EnumProfile") do
      local profile = cutils.parseParam (p, "EnumProfile")
      if profile then
        table.insert (profiles, profile)
      end
    end
    local best = tvwalle_pick_hdmi (profiles)
    if best then
      log:info (device, string.format ("TVWallE: the screen's sound setting '%s' (%d) for '%s'",
          best.name, best.index, device.properties ["device.name"] or ""))
      event:set_data ("selected-profile", best)
    end
  end
}:register ()
