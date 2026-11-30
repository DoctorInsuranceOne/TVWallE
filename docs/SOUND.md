# Sound

The TV dashboard can play a live call out loud (on a TV whose "Can listen to calls" switch is on in the CRM), so the kiosk sends its sound to the screen.

- **Out of the screen only.** Sound goes out through the display output (HDMI or DisplayPort; a DisplayPort-to-HDMI cable carries it too) to the TV's speakers. The PC's own speaker, headphone jack, line out and S/PDIF are switched off, so the PC under the TV never makes a sound. With the TV off or unplugged, nothing plays anywhere.
- **At full volume.** The PC sends full volume; the TV's remote sets how loud. (WirePlumber's own default for a new output is 40%.)

Firefox plays through PipeWire in the kiosk user's session, and WirePlumber picks the output. The rules are in `/etc/wireplumber/wireplumber.conf.d/50-tvwalle.conf` (in the repo: `rootfs/etc/wireplumber/wireplumber.conf.d/`): HDMI/DisplayPort outputs get priority 2500 (an analog output has about 1000), the PC's own outputs (speaker, headphones, line out, S/PDIF, and a USB speaker too) are disabled, and new outputs start at volume 1.0. When the setup installs a changed rules file, it clears the volumes and card settings WirePlumber remembered for the kiosk and restarts it, so the rules apply at once.

Linux names an output one of two ways, and the rules match both (by name, and by description when the name says nothing):

| | Display output | PC's own output |
|---|---|---|
| Most PCs | `…hdmi-stereo`, `…hdmi-stereo-extra1` ("Digital Stereo (HDMI)") | `…analog-stereo`, `…iec958-stereo` |
| Newer Intel PCs whose sound card has a UCM profile | `…HiFi__HDMI1__sink` ("HDMI / DisplayPort 1 Output") | `…HiFi__Headphones__sink`, `…HiFi__Speaker__sink`, `…HiFi__Line1__sink` |

## One sound card or two

On some PCs (the Dell OptiPlex 9020) the display's sound is a sound card of its own, next to the PC's own card; both run, and the rules only have to pick between their outputs.

On most newer PCs (likely the Beelink Mini S12 Pro) the display's sound and the headphone jack are **one card**, and Linux runs it in one setting (a "profile") at a time: for example "HDMI out + microphone in", or "headphones out + microphone in". WirePlumber chooses the profile whose connector has something plugged in, so with the TV on an HDMI port and the headphone jack empty it picks the HDMI one. Two things can make it pick the jack's profile instead, and then the TV is silent: something plugged into the headphone jack, or a jack the PC can't sense (it then counts as "maybe plugged in"). `sudo tvwalle-sound` shows which profile is in use and what each connector reports.

## Checking it

On the kiosk (or over SSH):

```bash
sudo tvwalle-sound
```

It shows the sound cards, which screen is on each display output and whether it takes sound (`monitor_present 1`, with the screen's model name), the outputs with the one in use marked `*` and its volume, each output's name and priority (2500 = the rules gave it to the screen), and each card's profiles and connectors (`available: no` = nothing plugged in there, as far as the PC can tell). Someone next to the TV can also run:

```bash
sudo tvwalle-sound tones
```

which plays a 2-second tone on each output in turn and names it.

What a working kiosk shows: the screen's model on a display output (`monitor_present 1`), and `* … Digital Stereo (HDMI) [vol: 1.00]` among the outputs. Firefox's streams go to that output.

## If there's no sound

- **No `monitor_present 1` line:** the screen doesn't report sound on that input (some monitors have no speakers), or the cable or adapter doesn't carry it. An active DisplayPort-to-HDMI adapter that strips audio does this.
- **The screen is there but the output in use is "Dummy Output":** the screen's output wasn't created; look at the card's profiles: one with `hdmi` in its name (`output:hdmi-stereo`, `output:hdmi-stereo-extra1` for the second port, …) should be `*` and available. On a one-card PC with an analog profile in use, unplug whatever is in the headphone jack; if the jack's connector shows `available: unknown` with nothing in it, the rules need to choose the profile themselves (not built yet: send the `tvwalle-sound` output).
- **An output with `hdmi` in its name but not priority 2500, or the PC's speaker still listed:** its name or description is a third kind the rules don't know yet; send the `tvwalle-sound` output.
- **Everything looks right but it's silent:** the TV's own volume or mute, or the TV set to send its sound elsewhere (a soundbar, optical out).
- **On the TV page itself,** sound plays only on a TV whose "Can listen to calls" switch is on, and only after a click on a call.

Tested on the Dell OptiPlex 9020 (Intel HD 4600, DisplayPort only, through a DisplayPort-to-HDMI cable): its display audio is a separate sound card ("HDA Intel HDMI"), and without these rules Linux sent the sound to the PC's built-in speaker (ALC3234) at 40%.

The matching itself was checked with WirePlumber 0.5.13's own rule matcher on the test VM against 16 output names of both kinds (2026-11-30). Not yet tried on a one-card PC: the Beelink Mini S12 Pro is the first.
