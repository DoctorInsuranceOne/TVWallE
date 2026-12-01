# Sound

The TV dashboard can play a live call out loud (on a TV whose "Can listen to calls" switch is on in the CRM), so the kiosk sends its sound to the screen.

- **Out of the screen only.** Sound goes out through the display output (HDMI or DisplayPort; a DisplayPort-to-HDMI cable carries it too) to the TV's speakers. The PC's own speaker, headphone jack, line out and S/PDIF are switched off, so the PC under the TV never makes a sound. With the TV off or unplugged, nothing plays anywhere.
- **At full volume.** A new output starts at full volume, and the TV's remote sets how loud. (WirePlumber's own default for a new output is 40%.)
- **Both can be changed from the controller** (TVWallE 1.3 and later): the **Sound** card on the web controller ([CONTROLLER.md](CONTROLLER.md)) chooses the screen or **this PC's audio jack**, sets the volume and mute, and plays a test tone. See "Choosing from the controller" below.

Firefox plays through PipeWire in the kiosk user's session, and WirePlumber picks the output. The rules are in `/etc/wireplumber/wireplumber.conf.d/50-tvwalle.conf` (in the repo: `rootfs/etc/wireplumber/wireplumber.conf.d/`): HDMI/DisplayPort outputs get priority 2500 (an analog output has about 1000), the PC's own outputs (speaker, headphones, line out, S/PDIF, and a USB speaker too) are disabled, and new outputs start at volume 1.0. When the setup installs a changed rules file, it clears the volumes and card settings WirePlumber remembered for the kiosk and restarts it, so the rules apply at once.

Linux names an output one of two ways, and the rules match both (by name, and by description when the name says nothing):

| | Display output | PC's own output |
|---|---|---|
| Most PCs | `…hdmi-stereo`, `…hdmi-stereo-extra1` ("Digital Stereo (HDMI)") | `…analog-stereo`, `…iec958-stereo` |
| Newer Intel PCs whose sound card has a UCM profile | `…HiFi__HDMI1__sink` ("HDMI / DisplayPort 1 Output") | `…HiFi__Headphones__sink`, `…HiFi__Speaker__sink`, `…HiFi__Line1__sink` |

## One sound card or two

On some PCs (the Dell OptiPlex 9020) the display's sound is a sound card of its own, next to the PC's own card; both run, and the rules only have to pick between their outputs.

On most newer PCs (the Beelink Mini S12 Pro, for one) the display's sound and the PC's own jacks are **one card**, and Linux runs it in one setting (a "profile") at a time: for example "HDMI out + microphone in", or "line out + microphone in". WirePlumber on its own picks the available profile with the highest priority, and analog ranks above HDMI (6565 against 5965). A jack the board can't sense counts as available, so on the Beelink it picked analog: the rules then switched that output off and the TV was silent.

So TVWallE adds a small WirePlumber script, `/usr/local/share/wireplumber/scripts/tvwalle/hdmi-profile.lua` (in the repo under `rootfs/usr/local/share/wireplumber/scripts/tvwalle/`), loaded by the same rules file. Before WirePlumber chooses, it looks for an HDMI/DisplayPort profile whose screen is plugged in (`available: yes`) and takes the highest-ranked one. With no screen plugged in it chooses nothing, and WirePlumber decides as before. It runs again whenever a card's profiles change, so switching the TV on later brings the sound back to it. It is loaded as `required`: in WirePlumber "optional" means "only if something else asks for it", so an optional script is never loaded.

## Choosing from the controller

The controller's **Sound** card, from any computer on the office network:

- **Sound goes to: the screen** (the default) uses the rules above.
- **Sound goes to: this PC's audio jack** is for speakers plugged into the PC. It copies `/usr/local/share/tvwalle/sound/pc-output.conf` into the kiosk user's own WirePlumber settings (`~kiosk/.config/wireplumber/wireplumber.conf.d/60-tvwalle-output.conf`) and restarts WirePlumber (about a second without sound). That file switches the PC's analog outputs back on with priority 2500, switches the screen's off, and turns off the one-card script so such a card runs on its analog setting. WirePlumber reads it after the rules above, so it wins. Choosing the screen again removes it. The setup keeps the choice and refreshes the file when a release changes it.
- **Volume and Mute** set the output in use, through `wpctl` on `@DEFAULT_AUDIO_SINK@`. WirePlumber keeps them per output across restarts, so the screen and the jack each remember their own. With nothing to play through (the screen setting with no screen on), the controller says so and changes nothing.
- **Play a test tone**: 2 seconds, 440 Hz, on the output in use.

The controller can't reach the kiosk user's sound itself; each action starts `tvwalle-sound@<action>.service`, which runs `/usr/local/lib/tvwalle/kiosk-sound` as the kiosk user ([CONTROLLER.md](CONTROLLER.md), "How it works").

Tested on the test VM (an analog card only): the PC's audio jack plays through "Built-in Audio Analog Stereo"; volume 40%, mute, unmute and the tone work; the 40% was still there after a WirePlumber restart; back on the screen setting, nothing plays (no screen with sound on the VM).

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
- **The screen is there but the output in use is "Dummy Output":** the screen's output wasn't created; look at the card's profiles: one with `hdmi` in its name (`output:hdmi-stereo`, `output:hdmi-stereo-extra1` for the second port, …) should be `*` and available. With the screen's connector `available: yes` and an analog profile still in use, TVWallE's script didn't run: check it is in `/usr/local/share/wireplumber/scripts/tvwalle/`, and look for WirePlumber errors with `sudo journalctl _UID=$(id -u kiosk) -b | grep -i wireplumber`. (The script notes each choice at WirePlumber's "info" level, which the journal doesn't keep unless `WIREPLUMBER_DEBUG=4` is set.)
- **An output with `hdmi` in its name but not priority 2500, or the PC's speaker still listed:** its name or description is a third kind the rules don't know yet; send the `tvwalle-sound` output.
- **Everything looks right but it's silent:** the TV's own volume or mute, or the TV set to send its sound elsewhere (a soundbar, optical out).
- **On the TV page itself,** sound plays only on a TV whose "Can listen to calls" switch is on, and only after a click on a call.

Tested on the Dell OptiPlex 9020 (Intel HD 4600, DisplayPort only, through a DisplayPort-to-HDMI cable): its display audio is a separate sound card ("HDA Intel HDMI"), and without these rules Linux sent the sound to the PC's built-in speaker (ALC3234) at 40%.

The matching itself was checked with WirePlumber 0.5.13's own rule matcher on the test VM against 16 output names of both kinds (2026-11-30). The Beelink Mini S12 Pro (Intel N100, 2026-11-30) is a one-card PC: "HDA Intel PCH" with four HDMI/DisplayPort connectors, line out, headphones and microphones. The TV (LG "SSCR2") showed on the first HDMI connector, the line out reported `available: yes` with nothing in it, the card was on `output:analog-stereo+input:analog-stereo`, and the kiosk played into "Dummy Output". The script's choice was tested on the test VM against that exact list of profiles (it takes `output:hdmi-stereo+input:analog-stereo`), a TV on the second port, the TV off, the Dell's HDMI card, an analog-only card and an HDMI connector reporting `unknown` (no choice); loading and running the hook was proved on the VM with a test copy matching its analog profile.
